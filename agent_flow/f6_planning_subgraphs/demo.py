"""F6 演示：Plan-Execute 拆解复杂研究请求，以及 Supervisor 分派对照。

在 agent_practice/ 根目录运行（只读本地账本，不需要模型 Key）：
    .venv/bin/python agent_flow/f6_planning_subgraphs/demo.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plan_execute_graph import run_research  # noqa: E402
from supervisor_graph import run_supervised  # noqa: E402


def show(title: str, result: dict) -> None:
    print(f"\n{'=' * 64}\n{title}\n{'=' * 64}")
    plan = result.get("plan")
    if plan is not None:
        print("计划：")
        for s in plan:
            print(f"  {s['id']}. [{s['tool']}] {s['reason']} {s.get('args')}")
    print("轨迹：", " -> ".join(result.get("audit", [])))
    print(f"状态：{result.get('status')}")
    print(result.get("final_report", ""))


def main() -> None:
    # 1) 多意图复杂请求：规划成 4 步并顺序执行。
    show(
        "场景 1：总资产 + 两只标的 + 已实现盈亏（Plan-Execute）",
        run_research(
            "帮我看下总资产、513050 和 518880 的持仓，以及累计已实现盈亏。"
        ),
    )

    # 2) 未知代码：子图返回结构化错误，汇总标注并给候选，不炸图。
    show(
        "场景 2：查不到的代码（部分失败，不阻断其余汇总）",
        run_research("999999 这只怎么样？"),
    )

    # 3) 无法识别：进入澄清分支而不是硬查。
    show(
        "场景 3：与持仓无关（澄清）",
        run_research("今天适合跑步吗？"),
    )

    # 4) Supervisor 对照：同样的多步请求，由调度者循环分派。
    result = run_supervised(
        "看下 513050 和 518880，再查下已实现盈亏。", max_steps=8
    )
    show("场景 4：Supervisor 分派（对照）", result)


if __name__ == "__main__":
    main()
