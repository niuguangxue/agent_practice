"""F6 规划：把一句复杂请求拆成有序、可执行的步骤（Plan）。

本模块用确定性规则做 planner，目的是离线、可复算地讲清“先规划再执行”的
状态结构。真实项目可把 ``rule_based_plan`` 换成 LLM planner：只要让模型输出
同样 schema 的 JSON（steps[].tool/args/reason），下游执行图无需改动。

步骤 tool 只有三个只读研究动作，与 M2 工具一一对应：
- account  ：整个账户快照（现金/总资产/总盈亏/持仓数）
- position ：单只标的详情，args={"code": ...}
- realized ：累计已实现盈亏
"""
from __future__ import annotations

import re
from typing import Any, Callable

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")

# 口语别名 -> 代码；M2 自身也能归一化名称，这里用于从整句中识别“提到了标的”。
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

ACCOUNT_WORDS = (
    "现金", "总资产", "账户", "仓位", "整体", "总览", "复盘", "市值合计",
    "浮动盈亏", "浮盈合计", "多少只",
)
REALIZED_WORDS = ("已实现", "落袋", "兑现", "卖出盈亏", "实现盈亏", "已卖出")

MAX_PLAN_STEPS = 8

PlannerFn = Callable[[str], dict[str, Any]]


def detect_instruments(text: str) -> list[str]:
    """按出现顺序去重提取请求中的代码/别名标的。"""
    found: list[str] = []
    lowered = text.lower()

    for match in CODE_RE.finditer(text):
        code = match.group(1)
        if code not in found:
            found.append(code)

    for alias, code in NAME_ALIASES.items():
        if alias in lowered and code not in found:
            found.append(code)

    return found


def _step(step_id: int, tool: str, reason: str, **args) -> dict[str, Any]:
    return {
        "id": f"s{step_id}",
        "tool": tool,
        "args": args,
        "reason": reason,
    }


def rule_based_plan(request: str, *, max_steps: int = MAX_PLAN_STEPS) -> dict[str, Any]:
    """把请求解析成计划。返回 {steps, source, needs_clarification, note}。

    顺序固定为：账户总览 -> 各标的明细 -> 已实现盈亏，便于测试与阅读。
    识别不出任何动作时 needs_clarification=True，由图走到澄清分支。
    """
    text = str(request or "")
    instruments = detect_instruments(text)
    want_account = any(w in text for w in ACCOUNT_WORDS)
    want_realized = any(w in text for w in REALIZED_WORDS)

    # 只提到具体标的、没有整体词时，不额外拉账户；反之“持仓/总资产”走账户。
    steps: list[dict[str, Any]] = []
    seq = 1

    if want_account:
        steps.append(_step(seq, "account", "请求包含账户整体/总览信息"))
        seq += 1

    for code in instruments:
        steps.append(_step(seq, "position", f"查询标的 {code} 详情", code=code))
        seq += 1

    if want_realized:
        steps.append(_step(seq, "realized", "查询已实现盈亏"))
        seq += 1

    steps = steps[:max_steps]

    if not steps:
        return {
            "steps": [],
            "source": "rule",
            "needs_clarification": True,
            "note": "没有识别到账户、标的或已实现盈亏相关查询，请补充代码/名称或想了解的指标。",
        }

    return {
        "steps": steps,
        "source": "rule",
        "needs_clarification": False,
        "note": f"已拆解为 {len(steps)} 个只读研究步骤。",
    }
