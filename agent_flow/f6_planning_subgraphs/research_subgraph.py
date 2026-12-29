"""F6 研究子图：执行计划中的单个只读步骤。

它是一张独立编译的 LangGraph 子图，有自己的状态结构，不感知父图的
request/plan/findings。父图只能通过 ``run_research_step`` 传入**白名单字段**
（tool_name/tool_args），子图也只向外返回一个裁剪后的 ``finding``。

这样做的两个收益（上下文隔离 / 上下文工程）：
1. 父图的大段对话、计划、历史结果不会被塞进每个工具节点；
2. M2 返回的完整原始 JSON 不直接进汇总上下文，只保留报告需要的字段，
   减少 token 与无关字段干扰。

工具全部只读，复用 finance_coach/m2 的计算与错误协议。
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

from common.finance_tools import load_m2, resolve_data_dir  # noqa: E402

ALLOWED_TOOLS = {"account", "position", "realized"}

# 父图允许传入子图的输入键（白名单），其余父级字段一律不进入。
SUBGRAPH_INPUT_KEYS = ("tool_name", "tool_args")


def _merge_list(left: list | None, right: list | None) -> list:
    return (left or []) + (right or [])


class ResearchState(TypedDict, total=False):
    tool_name: str
    tool_args: dict
    raw: dict          # 工具原始返回，仅子图内部使用，不流出到父图
    finding: dict
    audit: Annotated[list[str], _merge_list]


def _brief_available(candidates: Any, limit: int = 8) -> list[dict]:
    rows = candidates or []
    out = []
    for c in rows[:limit]:
        if isinstance(c, dict):
            out.append({"code": c.get("code"), "name": c.get("name")})
    return out


def _error_finding(tool: str, error: dict) -> dict:
    return {
        "ok": False,
        "kind": "error",
        "tool": tool,
        "error_type": (error or {}).get("type", "TOOL_ERROR"),
        "message": (error or {}).get("message", "工具返回失败"),
        "available_codes": _brief_available(
            (error or {}).get("available_codes")
            or (error or {}).get("candidates")
        ),
    }


def _normalize(tool: str, raw: dict) -> dict:
    """把 M2 大结果裁剪成汇总所需的最小结构。"""
    if tool == "account":
        return {
            "ok": True,
            "kind": "account",
            "cash": raw.get("cash"),
            "total_assets": raw.get("total_assets"),
            "realized_pnl_total": raw.get("realized_pnl_total"),
            "unrealized_pnl_total": raw.get("unrealized_pnl_total"),
            "position_count": len(raw.get("positions", []) or []),
            "missing_prices": raw.get("missing_prices", []) or [],
        }

    if tool == "position":
        return {
            "ok": True,
            "kind": "position",
            "code": raw.get("code"),
            "name": raw.get("name"),
            "quantity": raw.get("quantity"),
            "last_price": raw.get("last_price"),
            "market_value": raw.get("market_value"),
            "unrealized_pnl": raw.get("unrealized_pnl"),
            "status": raw.get("status"),
        }

    # realized
    return {
        "ok": True,
        "kind": "realized",
        "total": raw.get("total"),
        "count": raw.get("count"),
    }


def build_research_subgraph(data_dir: str | None = None):
    """编译单步研究子图。节点：validate -> call_tool -> normalize。"""
    m2 = load_m2()
    directory = resolve_data_dir(data_dir)

    def validate(state: ResearchState) -> dict:
        tool = state.get("tool_name", "")
        if tool not in ALLOWED_TOOLS:
            return {
                "finding": {
                    "ok": False,
                    "kind": "error",
                    "tool": tool,
                    "error_type": "INVALID_TOOL",
                    "message": f"不支持的研究动作：{tool!r}",
                    "available_codes": [],
                },
                "audit": ["validate:invalid-tool"],
            }
        return {"audit": ["validate:ok"]}

    def route_after_validate(state: ResearchState) -> str:
        return "finalize_error" if state.get("finding") else "call_tool"

    def call_tool(state: ResearchState) -> dict:
        tool = state["tool_name"]
        args = state.get("tool_args", {}) or {}
        try:
            if tool == "account":
                raw = m2.get_account_snapshot(data_dir=directory)
            elif tool == "position":
                raw = m2.get_position_detail(
                    code=args.get("code"), data_dir=directory
                )
            else:
                raw = m2.get_realized_pnl(data_dir=directory)
        except Exception as exc:  # noqa: BLE001 - 异常转结构化 finding，不炸父图循环
            return {
                "finding": {
                    "ok": False,
                    "kind": "error",
                    "tool": tool,
                    "error_type": "TOOL_EXCEPTION",
                    "message": f"{type(exc).__name__}: {exc}",
                    "available_codes": [],
                },
                "audit": ["call_tool:exception"],
            }

        if not isinstance(raw, dict) or not raw.get("ok", False):
            # 业务错误直接形成最终 finding，由条件边跳过 normalize。
            return {
                "finding": _error_finding(tool, (raw or {}).get("error", {})),
                "audit": ["call_tool:business-error"],
            }

        # 原始结果放内部通道，交给 normalize 裁剪；不直接作为最终 finding。
        return {"raw": raw, "audit": ["call_tool:ok"]}

    def route_after_call(state: ResearchState) -> str:
        return "finalize_error" if state.get("finding") else "normalize"

    def normalize(state: ResearchState) -> dict:
        tool = state["tool_name"]
        raw = state.get("raw", {})
        return {
            "finding": _normalize(tool, raw),
            "audit": ["normalize"],
        }

    graph = StateGraph(ResearchState)
    graph.add_node("validate", validate)
    graph.add_node("call_tool", call_tool)
    graph.add_node("normalize", normalize)

    graph.add_edge(START, "validate")
    graph.add_conditional_edges(
        "validate",
        route_after_validate,
        {"finalize_error": END, "call_tool": "call_tool"},
    )
    graph.add_conditional_edges(
        "call_tool",
        route_after_call,
        {"finalize_error": END, "normalize": "normalize"},
    )
    graph.add_edge("normalize", END)

    return graph.compile()


def subgraph_input(step: dict) -> dict:
    """父图 -> 子图的唯一输入映射：只取白名单字段。"""
    return {
        "tool_name": step.get("tool"),
        "tool_args": step.get("args", {}) or {},
    }


def run_research_step(subgraph, step: dict) -> dict:
    """执行一个计划步骤，返回带步骤元信息的 finding。

    父图调用这一层而不是直接把子图 state 铺开，确保：
    - 只传白名单输入；
    - 只回收 finding；
    - 给结果补上 step_id/reason，便于汇总与审计。
    """
    result = subgraph.invoke(subgraph_input(step))
    finding = result.get("finding", {}) or {}
    return {
        "step_id": step.get("id"),
        "tool": step.get("tool"),
        "reason": step.get("reason", ""),
        **finding,
    }
