"""F5 节点级 trace 演示图：展示如何用 Tracer.span 给 LangGraph 节点埋点。

图本身是确定性的“取价 -> 计算 -> 汇总”，不调用模型；真实项目里在节点内
调用 LLM 时，把 ``tracer.usage_callback()`` 通过 invoke 的 callbacks 传入，
token 会自动累计到当前 run（见 backends.F1AgentBackend）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import TypedDict

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langgraph.graph import END, START, StateGraph  # noqa: E402

from observability import Tracer  # noqa: E402


class ObserveState(TypedDict, total=False):
    holdings: dict[str, float]
    prices: dict[str, float]
    market_value: float
    summary: str


def build_observed_graph(tracer: Tracer | None = None):
    tracer = tracer or Tracer(None)

    def fetch_prices(state: ObserveState) -> dict:
        with tracer.span("fetch_prices"):
            # 演示用固定行情；真实场景这里是带重试的行情调用（见 F4）。
            prices = {"513050": 0.868, "518880": 7.38}
            return {"prices": prices}

    def compute(state: ObserveState) -> dict:
        with tracer.span("compute"):
            prices = state.get("prices", {})
            holdings = state.get("holdings", {})
            market_value = round(
                sum(qty * prices.get(code, 0.0) for code, qty in holdings.items()),
                2,
            )
            return {"market_value": market_value}

    def summarize(state: ObserveState) -> dict:
        with tracer.span("summarize"):
            mv = state.get("market_value", 0.0)
            # 模拟一次 LLM 汇总的 token 消耗（真实调用由回调自动统计）。
            tracer.add_usage(120, 48)
            return {"summary": f"持仓市值合计 {mv:.2f} 元（演示摘要）。"}

    graph = StateGraph(ObserveState)
    graph.add_node("fetch_prices", fetch_prices)
    graph.add_node("compute", compute)
    graph.add_node("summarize", summarize)
    graph.add_edge(START, "fetch_prices")
    graph.add_edge("fetch_prices", "compute")
    graph.add_edge("compute", "summarize")
    graph.add_edge("summarize", END)
    return graph.compile()
