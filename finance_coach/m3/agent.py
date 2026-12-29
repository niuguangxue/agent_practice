"""
M3：SQLite 持久化 + 幂等同步 + 工具调用审计。

Agent 行为和 M2 保持一致（三个只读工具、代码归一化、结构化错误、tool loop），
区别是：
- 数据来自 SQLite（repository.load_state），不再每次直接读 CSV；
- 启动时执行一次幂等同步（文件 hash 未变则跳过）；
- 每次工具调用写入 tool_calls 表，记录成败、错误类型和耗时。

运行（在 agent_practice/ 根目录）：
  .venv/bin/python finance_coach/m3/agent.py "518880 现在多少份，浮盈多少？"
手动同步：
  .venv/bin/python finance_coach/m3/sync.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import asdict
from pathlib import Path

from openai import OpenAI

import db
import repository
import sync

BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"
MAX_STEPS = 6
DB_PATH = db.DEFAULT_DB_PATH

client = OpenAI(
    api_key=os.environ.get("DOUBAO_API_KEY2") or "not-configured",
    base_url=BASE_URL,
    timeout=30.0,
    max_retries=1,
)

SYSTEM_PROMPT = """你是一个只读的持仓研究助手，基于本地 SQLite 账本和确定性计算结果回答问题。

工具选择：
- 问整体现金、总资产、总盈亏、仓位分布：调用 get_account_snapshot。
- 问某一只标的的数量、成本、最新价、市值、浮盈：调用 get_position_detail。
- 问已经卖出落袋的已实现盈亏、某只标的卖出赚了多少：调用 get_realized_pnl。

错误处理：
- 工具返回 ok=false 时，阅读 error.type 和 message；UNKNOWN_CODE / AMBIGUOUS_CODE 时
  参考 available_codes 或 candidates 修正参数后最多重试一次。
- 无法确定用户指哪只标的时，直接列出候选请用户确认，不要猜一个代码继续。

数字与安全边界：
1. 持仓、现金、盈亏、总资产必须来自工具结果，禁止凭记忆或猜测编造。
2. 缺价时明确说“未取到最新价”，不能用成本价冒充。
3. 不输出买入、卖出、加仓、减仓、目标价、止盈止损等交易指令或确定性投资建议。
4. 用简洁中文回答，金额默认保留两位小数，区分“已实现盈亏”和“浮动盈亏”。
"""


# ---------------- 代码归一化与返回结构 ----------------

_SUFFIX_RE = re.compile(r"\.(XSHG|XSHE|XHKG|SH|SZ|BJ|HK)$", re.IGNORECASE)
_PREFIX_RE = re.compile(r"^(SH|SZ|BJ|HK)(?=\d{4,6}$)", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")


def normalize_code(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        text = str(int(value)) if value.is_integer() else str(value)
    else:
        text = str(value)

    text = text.strip().upper()
    text = _SUFFIX_RE.sub("", text)
    text = _PREFIX_RE.sub("", text)
    text = _SPACE_RE.sub("", text)
    return text


def _name_matches(query: str, names: dict[str, str]) -> list[str]:
    q = query.strip().upper()
    if not q:
        return []

    exact = [c for c, n in names.items() if n.strip().upper() == q]
    if exact:
        return exact

    return [c for c, n in names.items() if n and q in n.strip().upper()]


def resolve_code(query, state: dict) -> tuple[str | None, str, list[str]]:
    norm = normalize_code(query)
    if not norm:
        return None, "empty", []

    known = set(state["names"]) | set(state["prices"])
    known |= {p.code for p in state["snapshot"].positions}

    for code in known:
        if normalize_code(code) == norm:
            return code, "code", []

    candidates = _name_matches(norm, state["names"])
    if len(candidates) == 1:
        exact = state["names"][candidates[0]].strip().upper() == norm
        return candidates[0], "name_exact" if exact else "name_fuzzy", []
    if len(candidates) > 1:
        return None, "ambiguous", candidates

    return None, "unknown", []


def _clean(value):
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _ok(data: dict) -> dict:
    return {"ok": True, **_clean(data)}


def _error(error_type: str, message: str, **extra) -> dict:
    return {
        "ok": False,
        "error": {"type": error_type, "message": message, **_clean(extra)},
    }


def _available_codes(state: dict) -> list[dict]:
    open_codes = {p.code for p in state["snapshot"].positions}
    result = [
        {"code": p.code, "name": p.name, "status": "open", "quantity": p.quantity}
        for p in state["snapshot"].positions
    ]
    for code, name in state["names"].items():
        if code not in open_codes:
            result.append({
                "code": code,
                "name": name,
                "status": "closed_or_no_open_position",
            })
    return result


def _realized_items(state: dict, code: str | None = None) -> list[dict]:
    items = state["realized_pnls"]
    if code is not None:
        items = [item for item in items if item.code == code]
    return [asdict(item) for item in items]


# ---------------- 工具实现（数据源：SQLite） ----------------

def get_account_snapshot(conn) -> dict:
    state = repository.load_state(conn)
    snap = state["snapshot"]
    realized_total = sum(r.realized_pnl for r in state["realized_pnls"])
    unrealized_total = sum(
        p.unrealized_pnl for p in snap.positions if p.unrealized_pnl is not None
    )

    return _ok({
        "currency": "CNY",
        "data_source": "本地 SQLite 账本（由 M0 示例 CSV 同步，非实时行情）",
        "initial_cash": state["initial_cash"],
        "cash": state["cash"],
        "realized_pnl_total": realized_total,
        "unrealized_pnl_total": unrealized_total if snap.is_complete else None,
        "positions": [asdict(p) for p in snap.positions],
        "market_value_known": snap.market_value_known,
        "known_total_assets": snap.known_total_assets,
        "total_assets": snap.total_assets,
        "missing_prices": snap.missing_prices,
        "is_complete": snap.is_complete,
    })


def get_position_detail(conn, code=None) -> dict:
    if code is None or not str(code).strip():
        return _error("INVALID_ARGUMENT", "缺少必填参数 code：请传入标的代码或名称。")

    state = repository.load_state(conn)
    resolved, match_by, candidates = resolve_code(code, state)

    if match_by == "ambiguous":
        return _error(
            "AMBIGUOUS_CODE",
            f"输入 {code!r} 匹配到多个标的，请用完整代码指定。",
            candidates=[
                {"code": c, "name": state["names"].get(c, "")} for c in candidates
            ],
        )

    if resolved is None:
        return _error(
            "UNKNOWN_CODE",
            f"账本中找不到标的 {code!r}，请核对代码；可参考 available_codes。",
            available_codes=_available_codes(state),
        )

    realized_items = _realized_items(state, resolved)
    realized_total = sum(i["realized_pnl"] for i in realized_items)
    snap_pos = next(
        (p for p in state["snapshot"].positions if p.code == resolved), None
    )

    base = {
        "code": resolved,
        "name": state["names"].get(resolved, ""),
        "match_by": match_by,
        "realized_pnl_total": realized_total,
        "realized_pnls": realized_items,
    }

    if snap_pos is not None:
        return _ok({**base, "status": "open", **asdict(snap_pos)})

    if resolved in state["names"]:
        return _ok({
            **base,
            "status": "closed",
            "quantity": 0.0,
            "note": "该标的当前无持仓，以下为历史卖出已实现盈亏。",
        })

    return _ok({
        **base,
        "status": "no_position",
        "quantity": 0.0,
        "last_price": state["prices"].get(resolved),
        "note": "账本中没有该标的的成交持仓，仅有行情代码。",
    })


def get_realized_pnl(conn, code=None) -> dict:
    if code is None or not str(code).strip():
        state = repository.load_state(conn)
        items = _realized_items(state)
        return _ok({
            "scope": "all",
            "count": len(items),
            "total": sum(i["realized_pnl"] for i in items),
            "items": items,
        })

    state = repository.load_state(conn)
    resolved, match_by, candidates = resolve_code(code, state)

    if match_by == "ambiguous":
        return _error(
            "AMBIGUOUS_CODE",
            f"输入 {code!r} 匹配到多个标的，请用完整代码指定。",
            candidates=[
                {"code": c, "name": state["names"].get(c, "")} for c in candidates
            ],
        )

    if resolved is None:
        return _error(
            "UNKNOWN_CODE",
            f"账本中找不到标的 {code!r}，无法查询已实现盈亏。",
            available_codes=_available_codes(state),
        )

    items = _realized_items(state, resolved)
    return _ok({
        "scope": "single",
        "code": resolved,
        "match_by": match_by,
        "count": len(items),
        "total": sum(i["realized_pnl"] for i in items),
        "items": items,
        "note": None if items else "该标的暂无卖出成交，因此没有已实现盈亏。",
    })


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_account_snapshot",
            "description": "查询整个账户的现金、持仓、市值、仓位、已实现/浮动盈亏和总资产。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_position_detail",
            "description": "查询单只标的的持仓、成本、最新价、浮盈和累计已实现盈亏；code 支持代码、交易所前后缀或名称。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "标的代码或名称"}
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_realized_pnl",
            "description": "查询已实现盈亏；不传 code 返回全部，传 code 只返回该标的。",
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "description": "可选；标的代码或名称"}},
                "required": [],
            },
        },
    },
]


def dispatch(name: str, arguments: str, step: int | None = None,
            db_path=None) -> dict:
    """执行工具并把本次调用写入 tool_calls 审计表。"""
    started = time.perf_counter()
    raw_arguments = arguments if isinstance(arguments, str) else json.dumps(
        arguments, ensure_ascii=False
    )
    conn = db.connect(db_path or DB_PATH)
    result: dict

    try:
        try:
            kwargs = json.loads(raw_arguments or "{}")
            if not isinstance(kwargs, dict):
                result = _error("INVALID_ARGUMENT", "工具参数必须是 JSON 对象。")
                kwargs = {}
        except json.JSONDecodeError as exc:
            result = _error("INVALID_ARGUMENT", f"工具参数不是合法 JSON：{exc}")
            kwargs = {}

        if "result" not in locals():
            try:
                if name == "get_account_snapshot":
                    result = get_account_snapshot(conn)
                elif name == "get_position_detail":
                    result = get_position_detail(conn, kwargs.get("code"))
                elif name == "get_realized_pnl":
                    result = get_realized_pnl(conn, kwargs.get("code"))
                else:
                    result = _error("UNKNOWN_TOOL", f"未注册的工具：{name}")
            except Exception as exc:
                result = _error(
                    "TOOL_EXECUTION_ERROR", f"{type(exc).__name__}: {exc}"
                )
    finally:
        duration_ms = int((time.perf_counter() - started) * 1000)
        try:
            repository.log_tool_call(
                conn,
                step=step,
                tool_name=name,
                arguments=raw_arguments,
                result=result if "result" in locals() else {"ok": False},
                duration_ms=duration_ms,
            )
        finally:
            conn.close()

    return result


def run_agent(user_text: str, verbose: bool = False, db_path=None) -> dict:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_text},
    ]
    trace: list[dict] = []

    for step in range(1, MAX_STEPS + 1):
        try:
            response = client.chat.completions.create(
                model=MODEL, messages=messages, tools=TOOLS, temperature=0
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
            if verbose:
                print(f"  [第{step}轮] 模型请求失败：{error}")
            return {"answer": "", "trace": trace, "error": error}

        msg = response.choices[0].message
        assistant_message = {"role": "assistant", "content": msg.content or ""}
        raw_calls = msg.tool_calls or []

        if raw_calls:
            assistant_message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in raw_calls
            ]
        messages.append(assistant_message)

        if not raw_calls:
            return {"answer": msg.content or "", "trace": trace, "error": None}

        for call in raw_calls:
            name = call.function.name
            arguments = call.function.arguments or "{}"
            if verbose:
                print(f"  [第{step}轮] {name}({arguments})")

            result = dispatch(name, arguments, step=step, db_path=db_path)
            trace.append({
                "step": step,
                "name": name,
                "arguments": arguments,
                "result": result,
            })
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

    return {
        "answer": "",
        "trace": trace,
        "error": f"达到最大工具调用轮数 {MAX_STEPS}，已熔断",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="M3 SQLite 持仓 Agent")
    parser.add_argument("question", nargs="*")
    parser.add_argument("--reset-sync", action="store_true", help="重建数据库后同步")
    args = parser.parse_args()

    question = " ".join(args.question).strip() or (
        "我现在持有什么？518880 的浮盈和已实现盈亏分别是多少？"
    )

    if not os.environ.get("DOUBAO_API_KEY2"):
        print("未读到 DOUBAO_API_KEY2，请先执行：source ~/.zshrc")
        raise SystemExit(1)

    summary = sync.sync_all(reset=args.reset_sync)
    status = ", ".join(f"{k}={v.get('status')}" for k, v in summary.items())
    print(f"[数据同步] {status}")

    print(f"你：{question}")
    print("-" * 60)
    result = run_agent(question, verbose=True)

    if result["error"]:
        print(f"\n请求失败：{result['error']}")
        raise SystemExit(1)

    print("-" * 60)
    print(result["answer"])


if __name__ == "__main__":
    main()
