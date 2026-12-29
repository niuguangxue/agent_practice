"""F0：LangGraph 最小复盘状态机（离线模拟，不接行情和真实 LLM）。

重点不是金融逻辑，而是掌握图的五个基本件：
- State：一次任务共享的状态；
- Node：读 state、返回局部更新的函数；
- 普通边：固定转移；
- 条件边：路由函数按 state 决定下一节点；
- 环与退出条件：失败重试必须有次数上限，外层还有 recursion_limit 兜底。

与 finance_coach/m6 的对应：
- sync / compute 对应 M6 的同步与 as-of 计算；
- mark_missing 对应“缺价但不用成本价代替”的警告分支；
- llm -> template 对应 M6 的“LLM 失败降级模板摘要”。
"""
from __future__ import annotations

from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

# LangGraph 默认 reducer 是“覆盖”。列表字段需要自定义追加合并，
# 同时兼容首次更新时 left 为 None 的情况。
def merge_list(left: list | None, right: list | None) -> list:
    return (left or []) + (right or [])


MISSING_PRICE_WARNING = "存在缺收盘价标的：报告标注“未取到”，不得用成本价代替最新价。"

# 图的最大 super-step 数（兜底，正常应由 max_llm_attempts 退出环）。
RECURSION_LIMIT = 50


class ReviewState(TypedDict, total=False):
    report_date: str
    prices_complete: bool

    # LLM 模拟参数：前 llm_fail_times 次调用强制失败，最多尝试 max_llm_attempts 次。
    llm_fail_times: int
    max_llm_attempts: int
    llm_attempts: int

    summary_source: str  # "" | "llm" | "template"
    last_error: str
    status: str

    # reducer：每个节点返回的列表会被追加，而不是覆盖。
    trace: Annotated[list[str], merge_list]
    warnings: Annotated[list[str], merge_list]


def initial_state(
    report_date: str = "2026-12-29",
    *,
    prices_complete: bool = True,
    llm_fail_times: int = 0,
    max_llm_attempts: int = 2,
) -> dict:
    """构造完整初始状态，避免 reducer 列表字段缺失。"""
    return {
        "report_date": report_date,
        "prices_complete": prices_complete,
        "llm_fail_times": llm_fail_times,
        "max_llm_attempts": max_llm_attempts,
        "llm_attempts": 0,
        "summary_source": "",
        "last_error": "",
        "status": "",
        "trace": [],
        "warnings": [],
    }


# ---------------- 节点 ----------------

def sync_prices(state: ReviewState) -> dict:
    return {"trace": ["sync"]}


def compute_snapshot(state: ReviewState) -> dict:
    # F0 不接 M0/M6 计算，只演示“计算完成后按数据完整性路由”。
    return {"trace": ["compute"]}


def mark_price_missing(state: ReviewState) -> dict:
    return {"trace": ["mark_missing"], "warnings": [MISSING_PRICE_WARNING]}


def generate_llm_summary(state: ReviewState) -> dict:
    attempt = state.get("llm_attempts", 0) + 1
    if attempt <= state.get("llm_fail_times", 0):
        return {
            "llm_attempts": attempt,
            "summary_source": "",
            "last_error": f"模拟第 {attempt} 次 LLM 调用失败",
            "trace": ["llm_failed"],
        }
    return {
        "llm_attempts": attempt,
        "summary_source": "llm",
        "last_error": "",
        "trace": ["llm"],
    }


def fallback_template_summary(state: ReviewState) -> dict:
    return {"summary_source": "template", "trace": ["template"]}


def finish(state: ReviewState) -> dict:
    # 缺价、降级都属于“带警告完成”，而不是任务整体失败。
    return {"status": "success", "trace": ["finish"]}


# ---------------- 路由 ----------------

def route_after_compute(state: ReviewState) -> str:
    return "ok" if state.get("prices_complete") else "missing"


def route_after_llm(state: ReviewState) -> str:
    if state.get("summary_source") == "llm":
        return "done"
    if state.get("llm_attempts", 0) < state.get("max_llm_attempts", 2):
        return "retry"
    return "fallback"


# ---------------- 构图 ----------------

def build_graph():
    graph = StateGraph(ReviewState)

    graph.add_node("sync", sync_prices)
    graph.add_node("compute", compute_snapshot)
    graph.add_node("mark_missing", mark_price_missing)
    graph.add_node("llm", generate_llm_summary)
    graph.add_node("template", fallback_template_summary)
    graph.add_node("finish", finish)

    graph.add_edge(START, "sync")
    graph.add_edge("sync", "compute")

    graph.add_conditional_edges(
        "compute",
        route_after_compute,
        {"ok": "llm", "missing": "mark_missing"},
    )
    graph.add_edge("mark_missing", "llm")

    # retry 映射回 llm，形成“失败重试”环；退出由 max_llm_attempts 控制。
    graph.add_conditional_edges(
        "llm",
        route_after_llm,
        {"done": "finish", "retry": "llm", "fallback": "template"},
    )
    graph.add_edge("template", "finish")
    graph.add_edge("finish", END)

    return graph.compile()


def run(state: dict) -> dict:
    app = build_graph()
    return app.invoke(state, config={"recursion_limit": RECURSION_LIMIT})
