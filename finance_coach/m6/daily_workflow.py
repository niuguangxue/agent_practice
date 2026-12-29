"""M6 跨天复盘工作流。

职责：
- 从 M3 SQLite 账本按交易日截取成交和截至当日的最新价（as-of）；
- 复用 M0 计算内核生成当日账户快照；
- 记录每次运行（daily_report_runs）和每日最新报告（daily_reports/daily_snapshots）；
- 摘要步骤失败时降级模板，行情缺失标记 warning，计算等关键失败则整次失败；
- 输出可直接查看的 Markdown/JSON 报告，支持指定日期补跑和重复运行幂等覆盖。

不接券商、不下单、不发布到外部 Web；这些属于后续部署/对接阶段。
"""
from __future__ import annotations

import json
import sys
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

M6_DIR = Path(__file__).resolve().parent
FINANCE_ROOT = M6_DIR.parent
M3_DIR = FINANCE_ROOT / "m3"
M0_DIR = FINANCE_ROOT / "m0"
# M0 上游示例目录：仅用于自动化测试构造跨天夹具，M6 运行默认读自己的 DATA_DIR。
M0_DATA = M0_DIR / "data"

sys.path.insert(0, str(M0_DIR))
sys.path.insert(0, str(M3_DIR))
sys.path.insert(0, str(M6_DIR))

import calc as finance_calc  # noqa: E402
import db as finance_db  # noqa: E402
import sync as finance_sync  # noqa: E402
from summary import llm_summary, template_summary  # noqa: E402

# M6 唯一默认数据集：CSV、SQLite、报告都在本模块 data/ 下。
DATA_DIR = M6_DIR / "data"
DEFAULT_DB_PATH = DATA_DIR / "finance.db"
REPORT_DIR = DATA_DIR / "reports"

M6_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_snapshots (
    report_date      TEXT PRIMARY KEY,
    cash             REAL NOT NULL,
    realized_total   REAL,
    unrealized_total REAL,
    total_assets     REAL,
    known_total_assets REAL,
    is_complete      INTEGER NOT NULL,
    missing_prices   TEXT NOT NULL,
    positions_json   TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_reports (
    report_date    TEXT PRIMARY KEY,
    status         TEXT NOT NULL,
    summary_source TEXT NOT NULL,
    summary        TEXT NOT NULL,
    warnings_json  TEXT NOT NULL,
    report_md      TEXT NOT NULL,
    report_json    TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_report_runs (
    run_id       TEXT PRIMARY KEY,
    report_date  TEXT NOT NULL,
    status       TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    steps_json   TEXT NOT NULL,
    warnings_json TEXT NOT NULL,
    error        TEXT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_date ON daily_report_runs(report_date, started_at);
"""


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def validate_date(date_str: str) -> str:
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"日期必须是 YYYY-MM-DD：{date_str!r}") from exc
    return date_str


def init_m6_db(conn) -> None:
    finance_db.init_db(conn)
    conn.executescript(M6_SCHEMA)
    conn.commit()


# ---------------- as-of 计算 ----------------

def load_state_as_of(conn, as_of: str) -> dict:
    """只使用 trade_date <= as_of 的成交，以及 price_date <= as_of 的最新价。"""
    validate_date(as_of)

    row = conn.execute(
        "SELECT initial_cash FROM account WHERE currency='CNY'"
    ).fetchone()
    if row is None:
        raise RuntimeError("账户未同步：account 表无 CNY 数据")
    initial_cash = float(row["initial_cash"])

    trade_rows = conn.execute(
        """
        SELECT trade_date, code, name, side, quantity, price, fee, currency
        FROM trades
        WHERE trade_date <= ?
        ORDER BY trade_date ASC, row_order ASC, trade_uid ASC
        """,
        (as_of,),
    ).fetchall()

    trades = [
        finance_calc.Trade(
            trade_date=r["trade_date"],
            code=r["code"],
            name=r["name"] or "",
            side=r["side"],
            quantity=float(r["quantity"]),
            price=float(r["price"]),
            fee=float(r["fee"]),
            currency=r["currency"],
        )
        for r in trade_rows
    ]

    price_rows = conn.execute(
        """
        SELECT code, price, price_date, updated_at
        FROM prices
        WHERE price_date <> '' AND price_date <= ?
        ORDER BY price_date DESC, updated_at DESC
        """,
        (as_of,),
    ).fetchall()
    prices: dict[str, float] = {}
    for r in price_rows:
        prices.setdefault(r["code"], float(r["price"]))

    positions, cash, realized_pnls = finance_calc.replay_trades(
        trades, initial_cash
    )
    snapshot = finance_calc.build_snapshot(positions, prices, cash)

    names: dict[str, str] = {}
    for t in trades:
        if t.name:
            names[t.code] = t.name

    day_trades = [asdict(t) for t in trades if t.trade_date == as_of]

    realized_total = sum(r.realized_pnl for r in realized_pnls)
    unrealized_total = (
        sum(p.unrealized_pnl for p in snapshot.positions
            if p.unrealized_pnl is not None)
        if snapshot.is_complete
        else None
    )

    return {
        "report_date": as_of,
        "initial_cash": initial_cash,
        "cash": cash,
        "realized_total": realized_total,
        "unrealized_total": unrealized_total,
        "market_value_known": snapshot.market_value_known,
        "known_total_assets": snapshot.known_total_assets,
        "total_assets": snapshot.total_assets,
        "missing_prices": snapshot.missing_prices,
        "is_complete": snapshot.is_complete,
        "positions": [asdict(p) for p in snapshot.positions],
        "day_trades": day_trades,
        "names": names,
    }


# ---------------- 报告渲染 ----------------

def _fmt_price(value) -> str:
    """价格动态精度：ETF 常见 3 位、股票 2 位，去掉多余尾零；None 显示未取到。"""
    if value is None:
        return "未取到"
    return f"{float(value):.4f}".rstrip("0").rstrip(".")


def render_markdown(state: dict, summary: str, summary_source: str,
                    warnings: list[str]) -> str:
    date = state["report_date"]
    lines = [
        f"# 每日持仓复盘 {date}",
        "",
        f"- 摘要来源：{summary_source}",
        f"- 数据完整性：{'完整' if state['is_complete'] else '存在缺价'}",
    ]

    if warnings:
        lines.append("- 警告：")
        for w in warnings:
            lines.append(f"  - {w}")

    lines += ["", "## 账户概览", ""]
    lines.append(f"- 现金：{state['cash']:,.2f} 元")
    lines.append(f"- 累计已实现盈亏：{state['realized_total']:,.2f} 元")

    if state["is_complete"]:
        lines.append(f"- 浮动盈亏合计：{state['unrealized_total']:,.2f} 元")
        lines.append(f"- 总资产：{state['total_assets']:,.2f} 元")
    else:
        missing = ", ".join(state["missing_prices"]) or "未知"
        lines.append(f"- 缺少最新价：{missing}")
        lines.append(
            f"- 仅按已计价持仓估算的资产合计：{state['known_total_assets']:,.2f} 元"
        )
        lines.append("- 完整浮动盈亏与总资产：未取到，暂不输出")

    lines += ["", "## 持仓", ""]
    if not state["positions"]:
        lines.append("当前空仓。")
    else:
        lines.append("| 代码 | 名称 | 数量 | 均价 | 最新价 | 市值 | 浮动盈亏 |")
        lines.append("|---|---|---:|---:|---:|---:|---:|")
        for p in state["positions"]:
            last = _fmt_price(p["last_price"])
            avg_cost = _fmt_price(p["avg_cost"])
            mv = "未取到" if p["market_value"] is None else f"{p['market_value']:,.2f}"
            upnl = (
                "未取到" if p["unrealized_pnl"] is None
                else f"{p['unrealized_pnl']:,.2f}"
            )
            lines.append(
                f"| {p['code']} | {p['name']} | {p['quantity']:g} | "
                f"{avg_cost} | {last} | {mv} | {upnl} |"
            )

    lines += ["", "## 当日成交", ""]
    if state["day_trades"]:
        lines.append("| 方向 | 代码 | 数量 | 价格 | 费用 |")
        lines.append("|---|---|---:|---:|---:|")
        for t in state["day_trades"]:
            lines.append(
                f"| {t['side']} | {t['code']} | {t['quantity']:g} | "
                f"{_fmt_price(t['price'])} | {t['fee']:.2f} |"
            )
    else:
        lines.append("无成交。")

    lines += ["", "## 复盘摘要", "", summary, ""]
    lines.append("> 本报告由本地确定性计算与模型摘要生成，不构成投资建议，不含交易指令。")
    return "\n".join(lines)


# ---------------- 工作流 ----------------

def _step_record(steps, name: str, status: str, detail: str = "",
                 started: float | None = None) -> None:
    import time
    duration_ms = None if started is None else int((time.perf_counter() - started) * 1000)
    steps.append({
        "name": name,
        "status": status,
        "detail": detail,
        "duration_ms": duration_ms,
    })


class _ObservableList(list):
    """steps 列表：每次 append 新步骤时回调 on_append，供 Web/SSE 实时推送。

    回调异常被吞掉，避免监控逻辑影响主工作流；不传回调时行为与普通 list 一致。
    """

    def __init__(self, iterable=(), on_append=None):
        super().__init__(iterable)
        self._on_append = on_append

    def append(self, item):
        super().append(item)
        if self._on_append is not None:
            try:
                self._on_append(item)
            except Exception:
                pass


def run_daily(
    report_date: str | None = None,
    *,
    data_dir: Path | str | None = None,
    db_path: Path | str | None = None,
    use_llm: bool = True,
    summarizer=None,
    write_files: bool = True,
    trigger_type: str = "manual",
    sync_enabled: bool = True,
    report_dir: Path | str | None = None,
    on_event=None,
) -> dict:
    """执行每日工作流。on_event 可选，每产生一个步骤记录就以 step dict 回调，
    供 M7 Web 层通过 SSE 推送；终态由返回值表达，回调只负责增量步骤。"""
    import time

    date = validate_date(report_date or datetime.now().date().isoformat())
    db_path = Path(db_path or DEFAULT_DB_PATH)
    data_dir = Path(data_dir) if data_dir else DATA_DIR
    report_dir = Path(report_dir) if report_dir else REPORT_DIR

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if write_files:
        report_dir.mkdir(parents=True, exist_ok=True)

    run_id = uuid.uuid4().hex[:12]
    started_at = now_iso()

    def _emit_step(step: dict) -> None:
        if on_event is not None:
            try:
                on_event(step)
            except Exception:
                pass

    steps = _ObservableList(on_append=_emit_step)
    warnings: list[str] = []
    conn = finance_db.connect(db_path)

    try:
        init_m6_db(conn)

        # 1) 同步：非致命。已有库时同步失败可继续用旧数据；空库则致命。
        t0 = time.perf_counter()
        if not sync_enabled:
            _step_record(steps, "sync", "skipped", "sync_enabled=False", t0)
        else:
            try:
                sync_summary = finance_sync.sync_all(
                    data_dir=data_dir, db_path=db_path
                )
                _step_record(
                    steps, "sync", "success",
                    json.dumps(sync_summary, ensure_ascii=False), t0,
                )
            except Exception as exc:
                has_account = conn.execute(
                    "SELECT 1 FROM account WHERE currency='CNY'"
                ).fetchone()
                if not has_account:
                    _step_record(steps, "sync", "failed", str(exc), t0)
                    return _finish_failed(
                        conn, run_id, date, trigger_type, steps, warnings,
                        f"首次同步失败且无本地账本：{exc}", started_at,
                    )
                warnings.append(
                    f"同步失败，沿用已有账本：{type(exc).__name__}: {exc}"
                )
                _step_record(steps, "sync", "degraded", str(exc), t0)

        # 2) as-of 计算：致命。
        t0 = time.perf_counter()
        try:
            state = load_state_as_of(conn, date)
            _step_record(steps, "compute_snapshot", "success", "", t0)
        except Exception as exc:
            _step_record(steps, "compute_snapshot", "failed", str(exc), t0)
            return _finish_failed(
                conn, run_id, date, trigger_type, steps, warnings,
                f"快照计算失败：{exc}", started_at,
            )

        if not state["is_complete"]:
            warnings.append(
                "缺少最新价：" + ", ".join(state["missing_prices"])
                + "；完整总资产/浮盈不可计算"
            )

        # 3) 快照持久化：致命。
        t0 = time.perf_counter()
        try:
            ts = now_iso()
            conn.execute(
                """
                INSERT INTO daily_snapshots (
                    report_date, cash, realized_total, unrealized_total,
                    total_assets, known_total_assets, is_complete, missing_prices,
                    positions_json, payload_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(report_date) DO UPDATE SET
                    cash=excluded.cash,
                    realized_total=excluded.realized_total,
                    unrealized_total=excluded.unrealized_total,
                    total_assets=excluded.total_assets,
                    known_total_assets=excluded.known_total_assets,
                    is_complete=excluded.is_complete,
                    missing_prices=excluded.missing_prices,
                    positions_json=excluded.positions_json,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    date,
                    state["cash"],
                    state["realized_total"],
                    state["unrealized_total"],
                    state["total_assets"],
                    state["known_total_assets"],
                    1 if state["is_complete"] else 0,
                    json.dumps(state["missing_prices"], ensure_ascii=False),
                    json.dumps(state["positions"], ensure_ascii=False),
                    json.dumps(state, ensure_ascii=False),
                    ts,
                ),
            )
            conn.commit()
            _step_record(steps, "persist_snapshot", "success", "", t0)
        except Exception as exc:
            _step_record(steps, "persist_snapshot", "failed", str(exc), t0)
            return _finish_failed(
                conn, run_id, date, trigger_type, steps, warnings,
                f"快照落库失败：{exc}", started_at,
            )

        # 4) 摘要：非致命，失败降级模板。
        t0 = time.perf_counter()
        summary_source = "template"
        summary_text = template_summary(state)

        if summarizer is not None:
            try:
                summary_text = summarizer(state)
                summary_source = "injected"
                _step_record(steps, "generate_summary", "success", summary_source, t0)
            except Exception as exc:
                warnings.append(f"自定义摘要失败，降级模板：{exc}")
                summary_source = "template_fallback"
                _step_record(steps, "generate_summary", "degraded", str(exc), t0)
        elif use_llm:
            try:
                summary_text = llm_summary(state)
                summary_source = "llm"
                _step_record(steps, "generate_summary", "success", "llm", t0)
            except Exception as exc:
                warnings.append(f"模型摘要失败，降级模板：{type(exc).__name__}: {exc}")
                summary_source = "template_fallback"
                _step_record(steps, "generate_summary", "degraded", str(exc), t0)
        else:
            _step_record(steps, "generate_summary", "success", "template", t0)

        report_md = render_markdown(state, summary_text, summary_source, warnings)
        report_json = json.dumps({
            "report_date": date,
            "status": "success",
            "summary_source": summary_source,
            "warnings": warnings,
            "snapshot": state,
            "summary": summary_text,
        }, ensure_ascii=False, indent=2)

        # 5) 报告落库与文件：致命。
        t0 = time.perf_counter()
        try:
            ts = now_iso()
            created = conn.execute(
                "SELECT created_at FROM daily_reports WHERE report_date=?",
                (date,),
            ).fetchone()
            created_at = created["created_at"] if created else ts

            conn.execute(
                """
                INSERT INTO daily_reports (
                    report_date, status, summary_source, summary,
                    warnings_json, report_md, report_json, created_at, updated_at
                ) VALUES (?, 'success', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(report_date) DO UPDATE SET
                    status='success',
                    summary_source=excluded.summary_source,
                    summary=excluded.summary,
                    warnings_json=excluded.warnings_json,
                    report_md=excluded.report_md,
                    report_json=excluded.report_json,
                    updated_at=excluded.updated_at
                """,
                (
                    date, summary_source, summary_text,
                    json.dumps(warnings, ensure_ascii=False),
                    report_md, report_json, created_at, ts,
                ),
            )

            if write_files:
                md_path = report_dir / f"{date}.md"
                json_path = report_dir / f"{date}.json"
                md_path.write_text(report_md, encoding="utf-8")
                json_path.write_text(report_json, encoding="utf-8")

            _step_record(steps, "persist_report", "success", "", t0)
        except Exception as exc:
            _step_record(steps, "persist_report", "failed", str(exc), t0)
            return _finish_failed(
                conn, run_id, date, trigger_type, steps, warnings,
                f"报告落库失败：{exc}", started_at,
            )

        finished_at = now_iso()
        conn.execute(
            """
            INSERT INTO daily_report_runs (
                run_id, report_date, status, trigger_type, steps_json,
                warnings_json, error, started_at, finished_at
            ) VALUES (?, ?, 'success', ?, ?, ?, NULL, ?, ?)
            """,
            (
                run_id, date, trigger_type,
                json.dumps(steps, ensure_ascii=False),
                json.dumps(warnings, ensure_ascii=False),
                started_at, finished_at,
            ),
        )
        conn.commit()

        return {
            "run_id": run_id,
            "report_date": date,
            "status": "success",
            "summary_source": summary_source,
            "warnings": warnings,
            "steps": steps,
            "report_md": report_md,
            "report_path": str(report_dir / f"{date}.md") if write_files else None,
        }
    finally:
        conn.close()


def _finish_failed(conn, run_id, date, trigger_type, steps, warnings,
                  error, started_at) -> dict:
    finished_at = now_iso()
    try:
        conn.execute(
            """
            INSERT INTO daily_report_runs (
                run_id, report_date, status, trigger_type, steps_json,
                warnings_json, error, started_at, finished_at
            ) VALUES (?, ?, 'failed', ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id, date, trigger_type,
                json.dumps(steps, ensure_ascii=False),
                json.dumps(warnings, ensure_ascii=False),
                error, started_at, finished_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "run_id": run_id,
        "report_date": date,
        "status": "failed",
        "error": error,
        "warnings": warnings,
        "steps": steps,
    }


def list_reports(db_path: Path | str | None = None) -> list[dict]:
    path = Path(db_path or DEFAULT_DB_PATH)
    conn = finance_db.connect(path)
    try:
        init_m6_db(conn)
        rows = conn.execute(
            """
            SELECT report_date, status, summary_source, updated_at
            FROM daily_reports ORDER BY report_date DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_report(date: str, db_path: Path | str | None = None) -> dict | None:
    validate_date(date)
    path = Path(db_path or DEFAULT_DB_PATH)
    conn = finance_db.connect(path)
    try:
        init_m6_db(conn)
        row = conn.execute(
            "SELECT * FROM daily_reports WHERE report_date=?", (date,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()
