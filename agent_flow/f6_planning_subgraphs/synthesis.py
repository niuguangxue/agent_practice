"""F6 汇总器：把各步骤 finding 确定性地拼成研究报告。

不调用 LLM：所有数字来自研究子图（M2 计算结果），避免模型编数字。
真实系统可在这一步换成 LLM 润色，但应保留结构化 finding 作为唯一数字来源，
并沿用只读、不构成交易建议的边界。
"""
from __future__ import annotations

from typing import Any


def money(value: Any) -> str:
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "未取到"


def price(value: Any) -> str:
    try:
        return f"{float(value):.4f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return "未取到"


def qty(value: Any) -> str:
    try:
        f = float(value)
        return str(int(f)) if f.is_integer() else f"{f:.2f}"
    except (TypeError, ValueError):
        return "未取到"


def _render_one(f: dict) -> str:
    tool = f.get("tool") or f.get("kind")

    if f.get("kind") == "error" or f.get("ok") is False:
        codes = f.get("available_codes") or []
        hint = ""
        if codes:
            names = "、".join(
                f"{c.get('code')}({c.get('name')})" for c in codes[:6]
            )
            hint = f" 可选标的：{names}。"
        return (
            f"- ⚠️ {f.get('step_id', '')} {tool} 未取到结果："
            f"[{f.get('error_type', 'ERROR')}] {f.get('message', '')}{hint}"
        )

    if tool == "account" or f.get("kind") == "account":
        missing = f.get("missing_prices") or []
        line = (
            f"- 账户：现金 {money(f.get('cash'))} 元，"
            f"总资产 {money(f.get('total_assets'))} 元，"
            f"已实现盈亏 {money(f.get('realized_pnl_total'))} 元，"
            f"浮动盈亏 {money(f.get('unrealized_pnl_total'))} 元，"
            f"持仓 {f.get('position_count', 0)} 只。"
        )
        if missing:
            line += f" {len(missing)} 只缺最新价，未用成本价代替。"
        return line

    if tool == "position" or f.get("kind") == "position":
        return (
            f"- {f.get('name')}（{f.get('code')}）："
            f"{qty(f.get('quantity'))} 份，最新价 {price(f.get('last_price'))}，"
            f"市值 {money(f.get('market_value'))} 元，"
            f"浮动盈亏 {money(f.get('unrealized_pnl'))} 元，"
            f"状态 {f.get('status', '未知')}。"
        )

    if tool == "realized" or f.get("kind") == "realized":
        return (
            f"- 已实现盈亏：累计 {money(f.get('total'))} 元"
            f"（{f.get('count', 0)} 笔卖出落袋，不含浮动盈亏）。"
        )

    return f"- {f.get('step_id', '')}：{f}"


def synthesize_report(request: str, findings: list[dict]) -> tuple[str, str]:
    """返回 (报告文本, 状态)。状态为 done / partial / empty。"""
    if not findings:
        return (
            "没有可汇总的研究结果：未能从请求中识别出可执行的只读查询，"
            "请补充标的代码/名称或想了解的指标。",
            "empty",
        )

    has_error = any(
        f.get("ok") is False or f.get("kind") == "error" for f in findings
    )
    status = "partial" if has_error else "done"

    lines = [f"# 持仓研究汇总（{request.strip()[:40]}）", ""]
    lines.extend(_render_one(f) for f in findings)
    lines.append("")
    lines.append(
        "> 数据来自本地账本只读计算；仅供复盘参考，不构成投资建议或交易指令。"
    )
    return "\n".join(lines), status
