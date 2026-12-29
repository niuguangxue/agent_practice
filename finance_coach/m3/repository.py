"""从 SQLite 读取数据，并复用 M0 确定性计算内核生成账户状态。

这里不重新实现盈亏口径：DB 只负责存取，replay/build_snapshot 仍来自 m0/calc.py。
返回的 state 结构与 M2 工具层使用的结构保持一致，便于对照“只换了数据源”。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import db

M0_DIR = Path(__file__).resolve().parent.parent / "m0"
sys.path.insert(0, str(M0_DIR))

import calc as finance_calc  # noqa: E402


def load_initial_cash(conn) -> float:
    row = conn.execute(
        "SELECT initial_cash FROM account WHERE currency = 'CNY'"
    ).fetchone()
    if row is None:
        raise RuntimeError("账户尚未同步：account 表无 CNY 数据，请先运行 sync.py")
    return float(row["initial_cash"])


def load_trades(conn) -> list[finance_calc.Trade]:
    # row_order 保留 CSV 内行序；同日成交的先后会影响超卖校验和成本结转。
    rows = conn.execute(
        """
        SELECT trade_date, code, name, side, quantity, price, fee, currency
        FROM trades
        ORDER BY trade_date ASC, row_order ASC, trade_uid ASC
        """
    ).fetchall()

    return [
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
        for r in rows
    ]


def load_latest_prices(conn) -> dict[str, float]:
    """每个 code 取 price_date 最新（同日再按 updated_at 最新）的价格。"""
    rows = conn.execute(
        """
        SELECT code, price, price_date, updated_at
        FROM prices
        ORDER BY price_date DESC, updated_at DESC
        """
    ).fetchall()

    latest: dict[str, float] = {}
    for row in rows:
        latest.setdefault(row["code"], float(row["price"]))
    return latest


def load_state(conn) -> dict:
    initial_cash = load_initial_cash(conn)
    trades = load_trades(conn)
    prices = load_latest_prices(conn)

    positions, cash, realized_pnls = finance_calc.replay_trades(
        trades, initial_cash
    )
    snapshot = finance_calc.build_snapshot(positions, prices, cash)

    names: dict[str, str] = {}
    for trade in trades:
        if trade.name:
            names[trade.code] = trade.name

    return {
        "initial_cash": initial_cash,
        "trades": trades,
        "prices": prices,
        "cash": cash,
        "realized_pnls": realized_pnls,
        "snapshot": snapshot,
        "names": names,
    }


def log_tool_call(
    conn,
    *,
    step: int | None,
    tool_name: str,
    arguments: str,
    result: dict,
    duration_ms: int,
) -> None:
    ok = bool(result.get("ok", True)) if isinstance(result, dict) else False
    error = result.get("error") if isinstance(result, dict) else None
    error_type = error.get("type") if isinstance(error, dict) else None

    conn.execute(
        """
        INSERT INTO tool_calls
            (created_at, step, tool_name, arguments, ok, error_type, duration_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now().isoformat(timespec="seconds"),
            step,
            tool_name,
            arguments,
            1 if ok else 0,
            error_type,
            duration_ms,
        ),
    )
    conn.commit()
