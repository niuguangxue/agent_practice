"""
M1：持仓研究 Agent 最小 tool-calling 闭环。

- 复用 M0 的离线计算内核 finance_coach/m0/calc.py 与 data/，不复制计算逻辑。
- 只注册一个只读工具 get_account_snapshot。
- 手写 Function Calling 循环：模型决定调用 -> 本地执行 -> tool 消息回填 -> 模型作答。
- 不接交易、不给买卖建议；缺价格时要求模型如实说明。

运行（在 agent_practice/ 根目录）：
  .venv/bin/python finance_coach/m1/agent.py "我现在持有什么？总资产多少？"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from openai import OpenAI

# ---- 复用 M0：按阶段保留 m0 目录，不移动/改写它 ----
FINANCE_ROOT = Path(__file__).resolve().parent.parent
M0_DIR = FINANCE_ROOT / "m0"
DATA_DIR = M0_DIR / "data"
sys.path.insert(0, str(M0_DIR))

import calc as finance_calc  # noqa: E402

# ---- 模型连接 ----
BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
MODEL = "doubao-seed-2-1-lite-260915"
MAX_STEPS = 6

client = OpenAI(
    api_key=os.environ.get("DOUBAO_API_KEY2") or "not-configured",
    base_url=BASE_URL,
    timeout=30.0,
    max_retries=1,
)

SYSTEM_PROMPT = """你是一个只读的持仓研究助手，基于本地账本和计算结果回答问题。

必须遵守：
1. 凡是涉及持仓、数量、成本、现金、市值、盈亏、仓位、总资产的问题，必须先调用
   get_account_snapshot 工具，禁止凭记忆或猜测编造数字。
2. 工具返回 is_complete=false 或 missing_prices 时，明确说明哪些标的缺少最新价、
   哪些汇总因此不完整，不能用成本价冒充最新价。
3. 你只做数据查询、计算口径解释和客观陈述；不输出买入、卖出、加仓、减仓、目标价、
   止盈止损等交易指令或确定性投资建议。
4. 用简洁中文回答，金额默认保留两位小数；回答中区分“已实现盈亏”和“浮动盈亏”。
"""


def _clean(value):
    """把 dataclass 转出的浮点统一收敛，避免 JSON 里出现过长小数。"""
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


# ---- 工具实现：M1 无参数，每次读取 M0 示例 CSV ----
def get_account_snapshot() -> dict:
    initial_cash = finance_calc.load_account(DATA_DIR / "account.csv")
    trades = finance_calc.load_trades(DATA_DIR / "trades_sample.csv")
    prices = finance_calc.load_prices(DATA_DIR / "prices_sample.csv")

    positions, cash, realized_pnls = finance_calc.replay_trades(
        trades, initial_cash
    )
    snapshot = finance_calc.build_snapshot(positions, prices, cash)

    return _clean({
        "currency": "CNY",
        "data_source": "本地 M0 示例 CSV（非实时行情）",
        "initial_cash": initial_cash,
        "cash": cash,
        "realized_pnl_total": sum(item.realized_pnl for item in realized_pnls),
        "realized_pnls": [asdict(item) for item in realized_pnls],
        "positions": [asdict(pos) for pos in snapshot.positions],
        "market_value_known": snapshot.market_value_known,
        "known_total_assets": snapshot.known_total_assets,
        "total_assets": snapshot.total_assets,
        "missing_prices": snapshot.missing_prices,
        "is_complete": snapshot.is_complete,
    })


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_account_snapshot",
            "description": (
                "读取本地持仓账本与最新价快照，返回现金、持仓数量/成本/市值/仓位、"
                "已实现盈亏、浮动盈亏、总资产，以及缺失价格标记。"
                "任何关于持有什么、仓位、成本、盈亏、现金或总资产的问题都应调用本工具。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    }
]


def dispatch(name: str, arguments: str) -> dict:
    """模型只给出工具名和参数，真正执行在这里；异常转成结构化错误回填。"""
    try:
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            return {"error": f"工具参数不是合法 JSON：{exc}"}

        if name == "get_account_snapshot":
            return get_account_snapshot()

        return {"error": f"未知工具：{name}"}
    except Exception as exc:  # 数据文件缺失、CSV 校验失败、计算异常等
        return {"error": f"{type(exc).__name__}: {exc}"}


def run_agent(user_text: str, verbose: bool = False) -> dict:
    """跑一轮完整 tool loop。返回 answer / trace / error，便于测试和后续 Web 化。"""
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
            return {
                "answer": msg.content or "",
                "trace": trace,
                "error": None,
            }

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
    parser = argparse.ArgumentParser(description="M1 持仓研究 Agent")
    parser.add_argument("question", nargs="*", help="要问的问题；不传则使用演示问题")
    args = parser.parse_args()

    question = " ".join(args.question).strip() or (
        "我现在持有什么？现金、总资产、已实现和浮动盈亏分别是多少？"
    )

    if not os.environ.get("DOUBAO_API_KEY2"):
        print("未读到 DOUBAO_API_KEY2，请先在终端执行：source ~/.zshrc")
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
