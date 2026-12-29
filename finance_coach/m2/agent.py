"""
M2：多工具路由 + 参数校验 + 可自纠错误。

相比 M1 的增量：
- 三个只读工具：账户总览 / 单标的详情 / 已实现盈亏（无参、必填参、可选参）。
- 代码归一化：兼容 sh518880、518880.SH、带空格等输入；支持用标的名称兜底匹配。
- 统一返回信封 {"ok": ..., "data"/"error"}；未知代码返回候选列表，供模型下一轮自纠。
- 已清仓、从未持有、缺参数、坏 JSON、未知工具分别给出明确错误类型，而不是抛异常中断。

仍然只读、不接交易；计算复用 M0，不复制口径。

运行（在 agent_practice/ 根目录）：
  .venv/bin/python finance_coach/m2/agent.py "518880 现在多少份，浮盈多少？"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict
from pathlib import Path

from openai import OpenAI

FINANCE_ROOT = Path(__file__).resolve().parent.parent
M0_DIR = FINANCE_ROOT / "m0"
DATA_DIR = M0_DIR / "data"
sys.path.insert(0, str(M0_DIR))

import calc as finance_calc  # noqa: E402

BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"
MAX_STEPS = 6

client = OpenAI(
    api_key=os.environ.get("DOUBAO_API_KEY2") or "not-configured",
    base_url=BASE_URL,
    timeout=30.0,
    max_retries=1,
)

SYSTEM_PROMPT = """你是一个只读的持仓研究助手，基于本地账本和确定性计算结果回答问题。

工具选择：
- 问整体现金、总资产、总盈亏、仓位分布：调用 get_account_snapshot。
- 问某一只标的的数量、成本、最新价、市值、浮盈：调用 get_position_detail。
- 问已经卖出落袋的已实现盈亏、某只标的卖出赚了多少：调用 get_realized_pnl。
- 代码不确定时，可先调用 get_account_snapshot 查看当前持仓。

错误处理：
- 工具返回 ok=false 时，阅读 error.type 和 message；UNKNOWN_CODE / AMBIGUOUS_CODE 时
  参考 available_codes 或 candidates 修正参数后最多重试一次，不要用同样的错误参数反复调用。
- 无法确定用户指哪只标的时，直接列出候选请用户确认，不要猜一个代码继续。

数字与安全边界：
1. 持仓、现金、盈亏、总资产必须来自工具结果，禁止凭记忆或猜测编造。
2. 缺价（missing_prices / last_price=null）时明确说“未取到最新价”，不能用成本价冒充。
3. 不输出买入、卖出、加仓、减仓、目标价、止盈止损等交易指令或确定性投资建议。
4. 用简洁中文回答，金额默认保留两位小数，并区分“已实现盈亏”和“浮动盈亏”。
"""


# ---------------- 数据加载与代码归一化 ----------------

def load_state(data_dir: Path | str | None = None) -> dict:
    """每次工具调用都从 CSV 重放（M2 不做缓存/持久化；增量同步是 M3 的事）。"""
    d = Path(data_dir) if data_dir else DATA_DIR

    initial_cash = finance_calc.load_account(d / "account.csv")
    trades = finance_calc.load_trades(d / "trades_sample.csv")
    prices = finance_calc.load_prices(d / "prices_sample.csv")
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


_SUFFIX_RE = re.compile(r"\.(XSHG|XSHE|XHKG|SH|SZ|BJ|HK)$", re.IGNORECASE)
_PREFIX_RE = re.compile(r"^(SH|SZ|BJ|HK)(?=\d{4,6}$)", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")


def normalize_code(value) -> str:
    """把常见代码写法归一化为 CSV 中的字符串代码；保留前导 0（港股 09985）。"""
    if value is None or isinstance(value, bool):
        return ""

    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        # 模型偶尔把代码当数字传成 518880.0；非整数代码不合法，转字符串后交给校验。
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

    exact = [code for code, name in names.items() if name.strip().upper() == q]
    if exact:
        return exact

    return [
        code
        for code, name in names.items()
        if name and q in name.strip().upper()
    ]


def resolve_code(query, state: dict) -> tuple[str | None, str, list[str]]:
    """
    返回 (code, match_by, candidates)。
    match_by: code / name_exact / name_fuzzy / unknown / ambiguous / empty
    """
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
        match_by = "name_exact" if state["names"][candidates[0]].strip().upper() == norm else "name_fuzzy"
        return candidates[0], match_by, []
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
    """当前持仓 + 历史成交代码，帮助模型/用户纠正代码。"""
    result: list[dict] = []
    open_codes = {p.code for p in state["snapshot"].positions}

    for pos in state["snapshot"].positions:
        result.append({
            "code": pos.code,
            "name": pos.name,
            "status": "open",
            "quantity": pos.quantity,
        })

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


# ---------------- 三个工具 ----------------

def get_account_snapshot(data_dir: Path | str | None = None) -> dict:
    state = load_state(data_dir)
    snap = state["snapshot"]
    realized_total = sum(r.realized_pnl for r in state["realized_pnls"])
    unrealized_total = sum(
        p.unrealized_pnl for p in snap.positions if p.unrealized_pnl is not None
    )

    return _ok({
        "currency": "CNY",
        "data_source": "本地 M0 示例 CSV（非实时行情）",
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


def get_position_detail(code=None, data_dir: Path | str | None = None) -> dict:
    if code is None or not str(code).strip():
        return _error(
            "INVALID_ARGUMENT",
            "缺少必填参数 code：请传入标的代码（如 518880）或名称。",
        )

    state = load_state(data_dir)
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
    realized_total = sum(item["realized_pnl"] for item in realized_items)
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
        base.update({"status": "open", **asdict(snap_pos)})
        return _ok(base)

    # 没有未平仓持仓：可能已清仓，或只有行情/历史代码。
    if resolved in state["names"]:
        base.update({
            "status": "closed",
            "quantity": 0.0,
            "note": "该标的当前无持仓，以下为历史卖出已实现盈亏。",
        })
        return _ok(base)

    last_price = state["prices"].get(resolved)
    base.update({
        "status": "no_position",
        "quantity": 0.0,
        "last_price": last_price,
        "note": "账本中没有该标的的成交持仓，仅有行情代码。",
    })
    return _ok(base)


def get_realized_pnl(code=None, data_dir: Path | str | None = None) -> dict:
    state = load_state(data_dir)

    if code is None or not str(code).strip():
        items = _realized_items(state)
        return _ok({
            "scope": "all",
            "count": len(items),
            "total": sum(i["realized_pnl"] for i in items),
            "items": items,
        })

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
        "note": None if items else "该标的暂无卖出成交，因此没有已实现盈亏；浮动盈亏请查持仓详情。",
    })


# ---------------- Function Calling 声明与分发 ----------------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_account_snapshot",
            "description": (
                "查询整个账户的现金、持仓列表、市值、仓位、已实现/浮动盈亏和总资产。"
                "适合问整体情况，不需要指定标的。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_position_detail",
            "description": (
                "查询单只标的的持仓数量、均价、成本、最新价、市值、浮动盈亏，"
                "以及该标的累计已实现盈亏。code 支持 6 位代码、带交易所前后缀的写法或标的名称。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "标的代码或名称，例如 518880、sh518880、518880.SH、黄金ETF",
                    }
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_realized_pnl",
            "description": (
                "查询已实现盈亏（卖出落袋部分）。不传 code 返回全部卖出明细与合计；"
                "传 code 只返回该标的。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "可选；标的代码或名称。不传则查询全部。",
                    }
                },
                "required": [],
            },
        },
    },
]


def dispatch(name: str, arguments: str, data_dir: Path | str | None = None) -> dict:
    try:
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            return _error("INVALID_ARGUMENT", f"工具参数不是合法 JSON：{exc}")

        if not isinstance(kwargs, dict):
            return _error("INVALID_ARGUMENT", "工具参数必须是 JSON 对象。")

        if name == "get_account_snapshot":
            return get_account_snapshot(data_dir)
        if name == "get_position_detail":
            return get_position_detail(kwargs.get("code"), data_dir)
        if name == "get_realized_pnl":
            return get_realized_pnl(kwargs.get("code"), data_dir)

        return _error("UNKNOWN_TOOL", f"未注册的工具：{name}")
    except Exception as exc:  # CSV 损坏、计算校验失败等也结构化返回，不中断 loop
        return _error("TOOL_EXECUTION_ERROR", f"{type(exc).__name__}: {exc}")


def run_agent(user_text: str, verbose: bool = False) -> dict:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_text},
    ]
    trace: list[dict] = []

    for step in range(1, MAX_STEPS + 1):
        try:
            response = client.chat.completions.create(
                model=MODEL,
                messages=messages,
                tools=TOOLS,
                temperature=0,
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

            result = dispatch(name, arguments)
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
    parser = argparse.ArgumentParser(description="M2 多工具持仓 Agent")
    parser.add_argument("question", nargs="*", help="要问的问题")
    args = parser.parse_args()

    question = " ".join(args.question).strip() or (
        "518880 现在持有多少份、成本和浮盈多少？我已经落袋了多少收益？"
    )

    if not os.environ.get("DOUBAO_API_KEY2"):
        print("未读到 DOUBAO_API_KEY2，请先执行：source ~/.zshrc")
        raise SystemExit(1)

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
