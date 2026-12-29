"""F0 命令行演示：跑四种分支，打印节点轨迹。

在 agent_flow/ 目录下：
    ../.venv/bin/python f0_graph_basics/demo.py
或在 agent_practice/ 根目录：
    .venv/bin/python agent_flow/f0_graph_basics/demo.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from graph import initial_state, run  # noqa: E402

CASES = [
    ("数据完整，LLM 一次成功",
     dict(prices_complete=True, llm_fail_times=0)),
    ("缺价：打标后继续，LLM 成功",
     dict(prices_complete=False, llm_fail_times=0)),
    ("LLM 首次超时，重试后成功",
     dict(prices_complete=True, llm_fail_times=1, max_llm_attempts=2)),
    ("LLM 持续失败，耗尽次数后降级模板",
     dict(prices_complete=True, llm_fail_times=99, max_llm_attempts=2)),
]


def main() -> None:
    for title, overrides in CASES:
        result = run(initial_state(**overrides))
        print(f"\n== {title} ==")
        print("轨迹:", " -> ".join(result["trace"]))
        print("摘要来源:", result["summary_source"], "| 状态:", result["status"])
        if result.get("llm_attempts"):
            print("LLM 尝试次数:", result["llm_attempts"])
        for warning in result.get("warnings", []):
            print("警告:", warning)
        if result.get("last_error"):
            print("保留的最后错误:", result["last_error"])


if __name__ == "__main__":
    main()
