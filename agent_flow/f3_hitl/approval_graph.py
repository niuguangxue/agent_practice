"""F3：报告发布前的人机协同审批图（LangGraph interrupt / Command resume）。

流程：

    START -> load_snapshot -> risk_check
        ├─ 无风险 ───────────────────────→ publish -> END
        └─ 有风险 -> approval_gate（interrupt 暂停，落审批单）
                          ├─ approve -> publish
                          ├─ reject  -> reject_final -> END
                          └─ edit    -> apply_edit -> publish -> END

关键机制：
- interrupt(payload) 把图挂起，状态由 F2 的 SqliteSaver 持久化，进程可退出；
- 外部用 Command(resume=decision) 在同一 thread 恢复，interrupt 返回人工决定；
- 已完成的前置节点（load/risk）不会重跑；但 approval_gate 节点 resume 时会从
  函数开头重新执行，因此节点内写审批单必须按确定性 task_id 幂等 upsert。

本图不调用 LLM、不回写账本 CSV；改价只作用于本次待发布报告的内存快照。
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Annotated, Any, TypedDict

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for path in (str(ROOT),):
    if path not in sys.path:
        sys.path.insert(0, path)

from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402

from common.finance_tools import load_m2, resolve_data_dir  # noqa: E402

DEFAULT_PRICE_JUMP_THRESHOLD = 0.10  # 单日涨跌幅绝对值阈值（教学规则）


def merge_list(left: list | None, right: list | None) -> list:
    return (left or []) + (right or [])


class ApprovalState(TypedDict, total=False):
    report_date: str
    data_dir: str
    price_jumps: dict[str, float]
    threshold: float

    snapshot: dict
    risks: list[dict]
    needs_approval: bool
    approval_reason: str

    decision: dict
    corrections: dict
    final_status: str
    published_report: dict

    audit: Annotated[list[str], merge_list]


# ---------------- 数据与计算 ----------------

def default_snapshot_provider(data_dir: str | None) -> dict:
    """复用 M2 只读账户快照（内部走 M0 移动加权成本计算）。"""
    m2 = load_m2()
    result = m2.get_account_snapshot(data_dir=resolve_data_dir(data_dir))
    if not result.get("ok", False):
        raise RuntimeError(f"读取账户快照失败：{result.get('error')}")
    return result


def detect_risks(
    snapshot: dict,
    price_jumps: dict[str, float] | None = None,
    threshold: float = DEFAULT_PRICE_JUMP_THRESHOLD,
) -> list[dict]:
    risks: list[dict] = []

    for pos in snapshot.get("positions", []):
        if pos.get("last_price") is None:
            risks.append({
                "type": "MISSING_PRICE",
                "code": pos.get("code"),
                "name": pos.get("name"),
                "message": f"{pos.get('name')}({pos.get('code')}) 缺最新价，不能用成本价代替。",
            })

    for code, pct in (price_jumps or {}).items():
        try:
            pct_value = float(pct)
        except (TypeError, ValueError):
            continue
        if abs(pct_value) >= threshold:
            risks.append({
                "type": "PRICE_JUMP",
                "code": str(code),
                "pct": round(pct_value, 4),
                "message": f"{code} 单日波动 {pct_value:+.1%} 超过阈值 {threshold:.0%}，需人工核对价格。",
            })

    return risks


def apply_price_overrides(snapshot: dict, overrides: dict[str, Any]) -> dict:
    """审批人改价后，对本次报告做确定性重算（不写回 CSV/数据库）。"""
    updated = copy.deepcopy(snapshot)
    positions = updated.get("positions", [])
    changed: dict[str, float] = {}

    for pos in positions:
        code = str(pos.get("code"))
        if code not in overrides:
            continue
        new_price = float(overrides[code])
        quantity = float(pos.get("quantity") or 0)
        cost_amount = float(pos.get("cost_amount") or 0)

        pos["last_price"] = new_price
        market_value = round(quantity * new_price, 2)
        pos["market_value"] = market_value
        pos["unrealized_pnl"] = round(market_value - cost_amount, 2)
        changed[code] = new_price

    total_market_value = round(
        sum(float(p.get("market_value") or 0) for p in positions), 2
    )
    total_unrealized = round(
        sum(float(p.get("unrealized_pnl") or 0) for p in positions), 2
    )
    cash = float(updated.get("cash") or 0)

    updated["positions"] = positions
    updated["market_value_total"] = total_market_value
    updated["unrealized_pnl_total"] = total_unrealized
    updated["total_assets"] = round(cash + total_market_value, 2)
    updated["price_corrections"] = changed
    return updated


def task_id_for(thread_id: str, report_date: str) -> str:
    return f"approval:{thread_id}:{report_date}"


# ---------------- 图工厂 ----------------

def build_approval_graph(
    task_store,
    *,
    snapshot_provider=None,
    checkpointer=None,
    threshold: float = DEFAULT_PRICE_JUMP_THRESHOLD,
):
    provider = snapshot_provider or default_snapshot_provider

    def load_snapshot(state: ApprovalState) -> dict:
        snapshot = provider(state.get("data_dir"))
        return {"snapshot": snapshot, "audit": ["load_snapshot"]}

    def risk_check(state: ApprovalState) -> dict:
        risks = detect_risks(
            state.get("snapshot", {}),
            state.get("price_jumps"),
            state.get("threshold", threshold),
        )
        reason = "；".join(r["message"] for r in risks) if risks else ""
        return {
            "risks": risks,
            "needs_approval": bool(risks),
            "approval_reason": reason,
            "audit": ["risk_check"],
        }

    def route_after_risk(state: ApprovalState) -> str:
        return "manual" if state.get("needs_approval") else "auto"

    def approval_gate(state: ApprovalState, config) -> dict:
        thread_id = config["configurable"]["thread_id"]
        report_date = state.get("report_date", "")
        task_id = task_id_for(thread_id, report_date)

        payload = {
            "task_id": task_id,
            "report_date": report_date,
            "reason": state.get("approval_reason"),
            "risks": state.get("risks", []),
            "snapshot": state.get("snapshot", {}),
            "allowed_actions": ["approve", "reject", "edit"],
        }

        # 幂等落待办；resume 重放本节点时会先重置为 pending，随后立即写决策。
        task_store.upsert_pending(
            task_id=task_id,
            thread_id=thread_id,
            report_date=report_date,
            reason=state.get("approval_reason", ""),
            payload=payload,
        )

        # 首次执行在此挂起；Command(resume=...) 后返回人工决定 dict。
        decision = interrupt(payload)

        action = (decision or {}).get("action", "approve")
        task_store.mark_decision(task_id, action, decision or {})
        return {
            "decision": decision or {"action": "approve"},
            "audit": [f"approval_decision:{action}"],
        }

    def route_after_decision(state: ApprovalState) -> str:
        action = (state.get("decision") or {}).get("action", "approve")
        if action == "reject":
            return "reject"
        if action == "edit":
            return "edit"
        return "approve"

    def apply_edit(state: ApprovalState) -> dict:
        overrides = (state.get("decision") or {}).get("price_overrides", {})
        corrected = apply_price_overrides(state.get("snapshot", {}), overrides)
        return {
            "snapshot": corrected,
            "corrections": overrides,
            "audit": ["apply_price_edit"],
        }

    def publish(state: ApprovalState, config) -> dict:
        thread_id = config["configurable"]["thread_id"]
        report_date = state.get("report_date", "")
        task_id = task_id_for(thread_id, report_date)

        if state.get("needs_approval"):
            task_store.mark_published(task_id)

        snapshot = state.get("snapshot", {})
        report = {
            "report_date": report_date,
            "status": "published",
            "total_assets": snapshot.get("total_assets"),
            "cash": snapshot.get("cash"),
            "unrealized_pnl_total": snapshot.get("unrealized_pnl_total"),
            "positions": snapshot.get("positions", []),
            "corrections": snapshot.get("price_corrections", {}),
            "approved": state.get("needs_approval", False),
            "decision_note": (state.get("decision") or {}).get("note", ""),
        }
        return {
            "final_status": "published",
            "published_report": report,
            "audit": ["publish"],
        }

    def reject_final(state: ApprovalState) -> dict:
        decision = state.get("decision") or {}
        return {
            "final_status": "rejected",
            "audit": [f"rejected:{decision.get('reason', '')}"],
        }

    graph = StateGraph(ApprovalState)
    graph.add_node("load_snapshot", load_snapshot)
    graph.add_node("risk_check", risk_check)
    graph.add_node("approval_gate", approval_gate)
    graph.add_node("apply_edit", apply_edit)
    graph.add_node("publish", publish)
    graph.add_node("reject_final", reject_final)

    graph.add_edge(START, "load_snapshot")
    graph.add_edge("load_snapshot", "risk_check")
    graph.add_conditional_edges(
        "risk_check",
        route_after_risk,
        {"manual": "approval_gate", "auto": "publish"},
    )
    graph.add_conditional_edges(
        "approval_gate",
        route_after_decision,
        {
            "approve": "publish",
            "edit": "apply_edit",
            "reject": "reject_final",
        },
    )
    graph.add_edge("apply_edit", "publish")
    graph.add_edge("publish", END)
    graph.add_edge("reject_final", END)

    return graph.compile(checkpointer=checkpointer)


def thread_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": str(thread_id)}}


def start_review(
    app,
    *,
    thread_id: str,
    report_date: str,
    data_dir: str | None = None,
    price_jumps: dict[str, float] | None = None,
) -> dict:
    initial = {
        "report_date": report_date,
        "data_dir": data_dir,
        "price_jumps": price_jumps or {},
        "threshold": DEFAULT_PRICE_JUMP_THRESHOLD,
        "audit": [],
    }
    return app.invoke(initial, thread_config(thread_id))


def resume_with_decision(app, thread_id: str, decision: dict) -> dict:
    return app.invoke(Command(resume=decision), thread_config(thread_id))


def get_pending_payload(app, thread_id: str) -> dict | None:
    """图挂起时，从 checkpoint 任务的 interrupt 中取出审批单。"""
    snapshot = app.get_state(thread_config(thread_id))
    if snapshot is None or not snapshot.tasks:
        return None
    for task in snapshot.tasks:
        for intr in getattr(task, "interrupts", []) or []:
            return intr.value
    return None
