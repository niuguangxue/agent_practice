"""F0 离线测试：不调用真实 LLM、不访问网络。

运行（agent_flow/ 目录）：
    ../.venv/bin/python f0_graph_basics/test_f0.py
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from graph import MISSING_PRICE_WARNING, initial_state, run  # noqa: E402


class F0GraphTest(unittest.TestCase):
    def test_happy_path(self):
        result = run(initial_state())
        self.assertEqual(
            result["trace"], ["sync", "compute", "llm", "finish"]
        )
        self.assertEqual(result["summary_source"], "llm")
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["warnings"], [])

    def test_missing_price_branch_continues(self):
        result = run(initial_state(prices_complete=False))
        self.assertEqual(
            result["trace"],
            ["sync", "compute", "mark_missing", "llm", "finish"],
        )
        self.assertIn(MISSING_PRICE_WARNING, result["warnings"])
        # 缺价只打警告，不阻断出报告。
        self.assertEqual(result["status"], "success")

    def test_retry_then_success(self):
        result = run(initial_state(llm_fail_times=1, max_llm_attempts=2))
        self.assertEqual(
            result["trace"],
            ["sync", "compute", "llm_failed", "llm", "finish"],
        )
        self.assertEqual(result["llm_attempts"], 2)
        self.assertEqual(result["summary_source"], "llm")

    def test_fallback_after_max_attempts(self):
        result = run(initial_state(llm_fail_times=99, max_llm_attempts=2))
        self.assertEqual(
            result["trace"],
            ["sync", "compute", "llm_failed", "llm_failed",
             "template", "finish"],
        )
        self.assertEqual(result["summary_source"], "template")
        # 降级模板仍是带警告的成功完成。
        self.assertEqual(result["status"], "success")

    def test_trace_accumulated_by_reducer(self):
        result = run(initial_state(llm_fail_times=1))
        # 若 reducer 是覆盖，trace 只会剩最后一个节点；这里应保留完整轨迹。
        self.assertGreater(len(result["trace"]), 1)
        self.assertEqual(result["trace"][0], "sync")
        self.assertEqual(result["trace"][-1], "finish")


if __name__ == "__main__":
    unittest.main(verbosity=2)
