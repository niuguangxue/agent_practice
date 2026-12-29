"""F1 命令行问答：真实模型 + M2 只读工具循环。

在 agent_practice/ 根目录：
    source ~/.zshrc   # 提供 DOUBAO_API_KEY2
    .venv/bin/python agent_flow/f1_react_tools/demo.py "513050 现在浮盈多少？"

不带问题时使用一个内置示例。可用 --data-dir 指定 CSV 目录。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for path in (str(ROOT), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

from graph import run_agent  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="F1 只读持仓 ReAct Agent")
    parser.add_argument(
        "question",
        nargs="?",
        default="我现在账户现金、总资产和浮动盈亏合计是多少？",
    )
    parser.add_argument("--data-dir", default=None, help="CSV 数据目录（默认 M6 data）")
    parser.add_argument("--max-rounds", type=int, default=6)
    args = parser.parse_args()

    print(f"问题：{args.question}\n")
    try:
        result = run_agent(
            args.question,
            data_dir=args.data_dir,
            max_tool_rounds=args.max_rounds,
        )
    except RuntimeError as exc:
        print(f"启动失败：{exc}")
        return

    if result["error"]:
        print("运行出错：", result["error"])
        return

    if result["tool_calls"]:
        print("工具调用轨迹：")
        for i, call in enumerate(result["tool_calls"], 1):
            print(f"  {i}. {call['name']} {call['args']}")
        print()

    if result["stopped_by_limit"]:
        print("（已触发工具轮数上限）")

    print("回答：")
    print(result["answer"] or "（模型未返回文本）")


if __name__ == "__main__":
    main()
