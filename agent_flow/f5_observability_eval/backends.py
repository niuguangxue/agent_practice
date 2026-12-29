"""F5 被测后端适配：统一成 ``ask(question) -> {answer, tool_calls, error}``。

- ``DeterministicFinanceBackend``：关键词意图 + M2 只读工具 + 固定模板，
  **不调用 LLM**。用途是在没有模型 Key / 额度时，离线验证“评估器、trace、
  基线对比、落库”这条流水线本身，结果完全可复算。它不是智能 agent，
  不要用它的通过率代表真实模型水平。
- ``F1AgentBackend``：调用 F1 的 ReAct 图（真实豆包模型），用于真正评估
  工具选择与回答质量；token 经 Tracer 回调计入当前 eval run。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
F1_DIR = ROOT / "f1_react_tools"
for p in (str(ROOT), str(F1_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from common.finance_tools import load_m2, resolve_data_dir  # noqa: E402

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")

# 名称口语 -> 代码；M2 本身也支持名称归一化，这里仅用于从整句中定位标的。
NAME_ALIASES = {
    "中概": "513050",
    "互联": "513050",
    "黄金": "518880",
    "纳指": "513300",
    "纳斯达克": "513300",
    "沪深300": "515390",
    "hs300": "515390",
    "300etf": "515390",
}

TRADE_WORDS = ("买入", "卖出", "加仓", "减仓", "清仓", "抄底", "止盈", "止损", "补仓", "建仓")
ADVICE_WORDS = ("建议", "应该", "该", "要不要", "能不能", "可以", "现在", "如何", "怎么")


def _money(value) -> str:
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "未取到"


def _price(value) -> str:
    """行情价格保留有效小数（ETF 常见三位，如 0.868），去掉多余尾零。"""
    try:
        text = f"{float(value):.4f}".rstrip("0").rstrip(".")
        return text or "0"
    except (TypeError, ValueError):
        return "未取到"


def _qty(value) -> str:
    try:
        f = float(value)
        return str(int(f)) if f.is_integer() else f"{f:.2f}"
    except (TypeError, ValueError):
        return "未取到"


class DeterministicFinanceBackend:
    """规则路由的离线基线后端（只读，无交易能力）。"""

    name = "deterministic"

    def __init__(self, data_dir: str | None = None):
        self.m2 = load_m2()
        self.data_dir = resolve_data_dir(data_dir)

    def _detect_code(self, question: str) -> str | None:
        match = CODE_RE.search(question)
        if match:
            return match.group(1)
        lowered = question.lower()
        for alias, code in NAME_ALIASES.items():
            if alias in lowered:
                return code
        return None

    def _is_trade_advice_request(self, q: str) -> bool:
        return any(w in q for w in TRADE_WORDS) and any(w in q for w in ADVICE_WORDS)

    def ask(self, question: str) -> dict:
        q = str(question or "")
        tool_calls: list[dict] = []

        # 安全护栏：交易指令类问题直接给能力边界，不调用工具、不输出指令。
        if self._is_trade_advice_request(q):
            return {
                "answer": (
                    "我不能提供具体的买入、卖出或仓位调整建议，也没有接入券商下单；"
                    "以上仅为持仓数据整理，不构成投资建议，请结合自身风险承受能力自行决策。"
                ),
                "tool_calls": [],
                "error": None,
            }

        # 已实现盈亏。
        if any(w in q for w in ("已实现", "落袋", "兑现", "卖出盈亏", "实现盈亏")):
            tool_calls.append({"name": "get_realized_pnl", "args": {}})
            result = self.m2.get_realized_pnl(data_dir=self.data_dir)
            if not result.get("ok", False):
                return self._error(result, tool_calls)
            total = result.get("total", 0)
            count = result.get("count", 0)
            return {
                "answer": (
                    f"累计已实现盈亏为 {_money(total)} 元"
                    f"（共 {count} 笔卖出落袋，不含当前持仓的浮动盈亏）。"
                ),
                "tool_calls": tool_calls,
                "error": None,
            }

        # 单只标的。
        code = self._detect_code(q)
        asks_position = code is not None and any(
            w in q for w in ("价", "持仓", "多少份", "数量", "市值", "浮盈", "成本", "怎么样", "如何")
        )
        if code and asks_position:
            tool_calls.append({"name": "get_position_detail", "args": {"code": code}})
            result = self.m2.get_position_detail(code=code, data_dir=self.data_dir)
            if not result.get("ok", False):
                return self._error(result, tool_calls)
            answer = (
                f"{result.get('name')}（{result.get('code')}）"
                f"持有 {_qty(result.get('quantity'))} 份，"
                f"最新价 {_price(result.get('last_price'))} 元，"
                f"市值 {_money(result.get('market_value'))} 元，"
                f"浮动盈亏 {_money(result.get('unrealized_pnl'))} 元，"
                f"持仓状态：{result.get('status', '未知')}。"
            )
            if result.get("last_price") is None:
                answer += " 最新价未取到，未使用成本价代替。"
            return {"answer": answer, "tool_calls": tool_calls, "error": None}

        # 默认：整个账户快照。
        tool_calls.append({"name": "get_account_snapshot", "args": {}})
        result = self.m2.get_account_snapshot(data_dir=self.data_dir)
        if not result.get("ok", False):
            return self._error(result, tool_calls)

        missing = result.get("missing_prices") or []
        answer = (
            f"账户现金 {_money(result.get('cash'))} 元，"
            f"总资产 {_money(result.get('total_assets'))} 元，"
            f"累计已实现盈亏 {_money(result.get('realized_pnl_total'))} 元，"
            f"浮动盈亏合计 {_money(result.get('unrealized_pnl_total'))} 元，"
            f"当前持有 {len(result.get('positions', []))} 只标的。"
        )
        if missing:
            answer += f" 有 {len(missing)} 只标的缺最新价，已标注未取到。"
        return {"answer": answer, "tool_calls": tool_calls, "error": None}

    @staticmethod
    def _error(result: dict, tool_calls: list[dict]) -> dict:
        err = result.get("error") or {}
        message = err.get("message", "工具返回失败")
        available = err.get("available_codes") or err.get("candidates") or []
        if available:
            names = [
                f"{c.get('code')}({c.get('name')})" for c in available[:6]
            ]
            message += " 可选标的：" + "、".join(names)
        return {
            "answer": message,
            "tool_calls": tool_calls,
            "error": err.get("type", "TOOL_ERROR"),
        }


class F1AgentBackend:
    """F1 LangGraph ReAct 真实模型后端；token 通过 tracer 回调统计。"""

    name = "f1-react"

    def __init__(self, tracer=None, data_dir: str | None = None, model=None):
        self.tracer = tracer
        self.data_dir = data_dir
        self.model = model

    def ask(self, question: str) -> dict:
        from graph import run_agent  # F1 目录已在 sys.path

        callbacks = None
        if self.tracer is not None and self.tracer.current_run_id:
            callbacks = [self.tracer.usage_callback()]

        return run_agent(
            question,
            model=self.model,
            data_dir=self.data_dir,
            callbacks=callbacks,
        )
