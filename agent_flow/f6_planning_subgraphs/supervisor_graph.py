"""F6 Supervisor 模式（与 Plan-Execute 对照）。

拓扑：

    START -> init -> supervisor ──dispatch──> worker
                       ^                       │
                       └───────────────────────┘
                       └─ 无任务/熔断 -> synthesize -> END

和 Plan-Execute 的区别：
- Plan-Execute 先产出完整计划，再按固定下标逐步推进；
- Supervisor 不依赖固定下标，每轮由“调度者”根据当前队列、已完成结果、
  熔断上限决定下一个 worker 还是收尾。本实现用确定性队列策略；把
  ``supervisor_node`` 的决策换成 LLM，即可根据中间结果动态改派、追加任务，
  这也是多专家 worker 分工的常见形态。

两种编排都复用同一个 ``research_subgraph``，子图与汇总器不重复实现。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, TypedDict

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langgraph.graph import END, START, StateGraph  # noqa: E402

from planning import rule_based_plan  # noqa: E402
from research_subgraph import (  # noqa: E402
    build_research_subgraph,
    run_research_step,
)
from synthesis import synthesize_report  # noqa: E402


def merge_list(left: list | None, right: list | None) -> list:
    return (left or []) + (right or [])


class SupervisorState(TypedDict, total=False):
    request: str
    pending: list[dict]
    active: dict | None
    dispatch: str
    steps_used: int
    truncated: bool
    findings: Annotated[list[dict], merge_list]
    final_report: str
    status: str
    audit: Annotated[list[str], merge_list]


def build_supervisor_graph(
    *,
    data_dir: str | None = None,
    max_steps: int = 8,
    research_subgraph=None,
):
    subgraph = research_subgraph or build_research_subgraph(data_dir)

    def init_node(state: SupervisorState) -> dict:
        planned = rule_based_plan(state.get("request", ""))
        return {
            "pending": planned.get("steps", []),
            "active": None,
            "steps_used": 0,
            "truncated": False,
            "audit": ["init"],
        }

    def supervisor_node(state: SupervisorState) -> dict:
        used = int(state.get("steps_used", 0))
        pending = list(state.get("pending", []) or [])

        # 熔断：达到 worker 调用上限后强制收尾，避免异常循环。
        if used >= max_steps:
            return {
                "dispatch": "synthesize",
                "truncated": bool(pending),
                "audit": [f"supervisor:limit@{used}"],
            }

        if pending:
            step = pending.pop(0)
            return {
                "pending": pending,
                "active": step,
                "dispatch": "worker",
                "audit": [f"supervisor:dispatch:{step.get('tool')}"],
            }

        return {"dispatch": "synthesize", "audit": ["supervisor:finish"]}

    def route_after_supervisor(state: SupervisorState) -> str:
        return "worker" if state.get("dispatch") == "worker" else "synthesize"

    def worker_node(state: SupervisorState) -> dict:
        step = state.get("active") or {}
        finding = run_research_step(subgraph, step)
        return {
            "findings": [finding],
            "steps_used": int(state.get("steps_used", 0)) + 1,
            "audit": [f"worker:{step.get('id')}:{step.get('tool')}"],
        }

    def synthesize_node(state: SupervisorState) -> dict:
        report, status = synthesize_report(
            state.get("request", ""), state.get("findings", [])
        )
        if state.get("truncated"):
            report += "\n\n> 注：步骤数达到上限，剩余计划未执行（熔断保护）。"
            status = "partial" if status == "done" else status
        return {"final_report": report, "status": status, "audit": ["synthesize"]}

    graph = StateGraph(SupervisorState)
    graph.add_node("init", init_node)
    graph.add_node("supervisor", supervisor_node)
    graph.add_node("worker", worker_node)
    graph.add_node("synthesize", synthesize_node)

    graph.add_edge(START, "init")
    graph.add_edge("init", "supervisor")
    graph.add_conditional_edges(
        "supervisor",
        route_after_supervisor,
        {"worker": "worker", "synthesize": "synthesize"},
    )
    graph.add_edge("worker", "supervisor")
    graph.add_edge("synthesize", END)

    return graph.compile()


def run_supervised(
    request: str,
    *,
    data_dir: str | None = None,
    max_steps: int = 8,
    research_subgraph=None,
) -> dict:
    app = build_supervisor_graph(
        data_dir=data_dir,
        max_steps=max_steps,
        research_subgraph=research_subgraph,
    )
    return app.invoke(
        {"request": request, "findings": [], "audit": []},
        config={"recursion_limit": 80},
    )
