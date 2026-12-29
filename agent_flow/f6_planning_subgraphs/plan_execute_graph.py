"""F6 Plan-and-Execute 父图。

拓扑：

    START -> plan
        ├─ 有步骤 -> execute_step ──还有步骤──┐
        │                 ^                  │
        │                 └──── 下一步 ───────┘
        └─ 无步骤 -> clarify -> END
    execute 全部完成 -> synthesize -> END

与 F0 的手写循环是同一类状态机，但这里的每一步执行都委托给独立的
``research_subgraph``，父图只保存计划、下标和结构化 findings。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Any, TypedDict

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langgraph.graph import END, START, StateGraph  # noqa: E402

from planning import PlannerFn, rule_based_plan  # noqa: E402
from research_subgraph import (  # noqa: E402
    build_research_subgraph,
    run_research_step,
)
from synthesis import synthesize_report  # noqa: E402


def merge_list(left: list | None, right: list | None) -> list:
    return (left or []) + (right or [])


class PlanExecuteState(TypedDict, total=False):
    request: str
    plan: list[dict]
    plan_note: str
    step_index: int
    findings: Annotated[list[dict], merge_list]
    final_report: str
    status: str
    audit: Annotated[list[str], merge_list]


def build_plan_execute_graph(
    *,
    data_dir: str | None = None,
    planner: PlannerFn | None = None,
    research_subgraph=None,
    checkpointer=None,
):
    planner_fn = planner or rule_based_plan
    subgraph = research_subgraph or build_research_subgraph(data_dir)

    def plan_node(state: PlanExecuteState) -> dict:
        planned = planner_fn(state.get("request", ""))
        return {
            "plan": planned.get("steps", []),
            "plan_note": planned.get("note", ""),
            "step_index": 0,
            "audit": [f"plan:{len(planned.get('steps', []))}steps"],
        }

    def route_after_plan(state: PlanExecuteState) -> str:
        return "execute" if state.get("plan") else "clarify"

    def execute_step(state: PlanExecuteState) -> dict:
        index = int(state.get("step_index", 0))
        steps = state.get("plan", [])
        step = steps[index]
        finding = run_research_step(subgraph, step)
        return {
            "findings": [finding],
            "step_index": index + 1,
            "audit": [f"execute:{step.get('id')}:{step.get('tool')}"],
        }

    def route_after_execute(state: PlanExecuteState) -> str:
        index = int(state.get("step_index", 0))
        return "execute" if index < len(state.get("plan", [])) else "synthesize"

    def synthesize_node(state: PlanExecuteState) -> dict:
        report, status = synthesize_report(
            state.get("request", ""), state.get("findings", [])
        )
        return {
            "final_report": report,
            "status": status,
            "audit": ["synthesize"],
        }

    def clarify_node(state: PlanExecuteState) -> dict:
        return {
            "final_report": state.get("plan_note")
            or "未能识别可执行的研究步骤，请补充更具体的问题。",
            "status": "clarify",
            "audit": ["clarify"],
        }

    graph = StateGraph(PlanExecuteState)
    graph.add_node("plan", plan_node)
    graph.add_node("execute_step", execute_step)
    graph.add_node("synthesize", synthesize_node)
    graph.add_node("clarify", clarify_node)

    graph.add_edge(START, "plan")
    graph.add_conditional_edges(
        "plan",
        route_after_plan,
        {"execute": "execute_step", "clarify": "clarify"},
    )
    graph.add_conditional_edges(
        "execute_step",
        route_after_execute,
        {"execute": "execute_step", "synthesize": "synthesize"},
    )
    graph.add_edge("synthesize", END)
    graph.add_edge("clarify", END)

    return graph.compile(checkpointer=checkpointer)


def run_research(
    request: str,
    *,
    data_dir: str | None = None,
    planner: PlannerFn | None = None,
    research_subgraph=None,
) -> dict[str, Any]:
    """一次性运行 Plan-Execute 研究，返回最终状态字典。"""
    app = build_plan_execute_graph(
        data_dir=data_dir,
        planner=planner,
        research_subgraph=research_subgraph,
    )
    return app.invoke(
        {"request": request, "findings": [], "audit": []},
        config={"recursion_limit": 60},
    )
