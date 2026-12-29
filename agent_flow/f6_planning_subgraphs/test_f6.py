"""F6 离线测试：规划、研究子图隔离、Plan-Execute 循环、Supervisor 分派与熔断。

使用 M2 只读工具读 M6 当前数据集；另用 Spy/Fake 子图验证上下文白名单与循环，
不调用 LLM。

运行：
    .venv/bin/python agent_flow/f6_planning_subgraphs/test_f6.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from planning import detect_instruments, rule_based_plan  # noqa: E402
from plan_execute_graph import build_plan_execute_graph, run_research  # noqa: E402
from research_subgraph import (  # noqa: E402
    SUBGRAPH_INPUT_KEYS,
    build_research_subgraph,
    subgraph_input,
)
from supervisor_graph import build_supervisor_graph, run_supervised  # noqa: E402


class PlanningTest(unittest.TestCase):
    def test_multi_intent_ordered_steps(self):
        plan = rule_based_plan(
            "看下总资产、513050 和 518880，还有累计已实现盈亏。"
        )
        tools = [s["tool"] for s in plan["steps"]]
        self.assertEqual(tools, ["account", "position", "position", "realized"])
        codes = [s["args"].get("code") for s in plan["steps"] if s["tool"] == "position"]
        self.assertEqual(codes, ["513050", "518880"])
        self.assertFalse(plan["needs_clarification"])

    def test_alias_and_code_dedup(self):
        instruments = detect_instruments("中概互联 513050 和 513050")
        self.assertEqual(instruments, ["513050"])

    def test_clarification_when_no_intent(self):
        plan = rule_based_plan("今天天气怎么样")
        self.assertEqual(plan["steps"], [])
        self.assertTrue(plan["needs_clarification"])
        self.assertIn("note", plan)

    def test_max_steps_truncation(self):
        text = " ".join(f"51305{i}" for i in range(9))
        plan = rule_based_plan(text, max_steps=3)
        self.assertEqual(len(plan["steps"]), 3)


class ResearchSubgraphTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.subgraph = build_research_subgraph()
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"M2/数据不可用：{exc}")

    def test_input_whitelist(self):
        payload = subgraph_input({
            "id": "s1", "tool": "position", "args": {"code": "513050"},
            "reason": "不应进入子图的额外字段",
        })
        self.assertEqual(set(payload.keys()), set(SUBGRAPH_INPUT_KEYS))
        self.assertEqual(payload["tool_name"], "position")

    def test_account_finding_trimmed(self):
        result = self.subgraph.invoke({
            "tool_name": "account", "tool_args": {},
        })
        f = result["finding"]
        self.assertTrue(f["ok"])
        self.assertEqual(f["kind"], "account")
        self.assertNotIn("positions", f)  # 原始大列表已被裁剪
        self.assertEqual(f["position_count"], 4)
        self.assertAlmostEqual(float(f["cash"]), 98438.4, places=2)

    def test_position_keeps_three_decimal_price(self):
        result = self.subgraph.invoke({
            "tool_name": "position", "tool_args": {"code": "513050"},
        })
        f = result["finding"]
        self.assertEqual(f["last_price"], 0.868)
        self.assertEqual(f["market_value"], 434.0)

    def test_unknown_code_structured_error(self):
        result = self.subgraph.invoke({
            "tool_name": "position", "tool_args": {"code": "999999"},
        })
        f = result["finding"]
        self.assertFalse(f["ok"])
        self.assertEqual(f["error_type"], "UNKNOWN_CODE")
        self.assertTrue(f["available_codes"])

    def test_invalid_tool(self):
        result = self.subgraph.invoke({
            "tool_name": "place_order", "tool_args": {},
        })
        self.assertEqual(result["finding"]["error_type"], "INVALID_TOOL")


class SpySubgraph:
    """记录父图传入的输入，并返回可控 finding，用于验证隔离与循环。"""

    def __init__(self, finding=None):
        self.inputs: list[dict] = []
        self.finding = finding or {"ok": True, "kind": "account", "cash": 1.0}

    def invoke(self, payload):
        self.inputs.append(payload)
        return {"finding": dict(self.finding)}


class PlanExecuteGraphTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            build_research_subgraph()
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"M2/数据不可用：{exc}")

    def test_multi_step_end_to_end(self):
        result = run_research(
            "看下总资产、513050、518880 和累计已实现盈亏。"
        )
        self.assertEqual(result["status"], "done")
        self.assertEqual(len(result["findings"]), 4)
        self.assertEqual(result["step_index"], 4)
        report = result["final_report"]
        self.assertIn("98438.40", report)
        self.assertIn("0.868", report)
        self.assertIn("738.00", report)
        self.assertIn("0.00", report)
        self.assertIn("synthesize", result["audit"])

    def test_partial_failure_does_not_crash_loop(self):
        result = run_research("查下 513050 和 999999。")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["findings"]), 2)
        self.assertIn("UNKNOWN_CODE", result["final_report"])

    def test_clarify_branch(self):
        result = run_research("无关内容")
        self.assertEqual(result["status"], "clarify")
        self.assertEqual(result["findings"], [])
        self.assertIn("补充", result["final_report"])

    def test_parent_only_passes_whitelisted_input(self):
        spy = SpySubgraph()

        def two_steps(_request):
            return {
                "steps": [
                    {"id": "s1", "tool": "account", "args": {}, "reason": "r1"},
                    {"id": "s2", "tool": "realized", "args": {}, "reason": "r2"},
                ],
                "needs_clarification": False,
                "note": "",
            }

        app = build_plan_execute_graph(planner=two_steps, research_subgraph=spy)
        app.invoke(
            {"request": "父请求", "findings": [], "audit": []},
            config={"recursion_limit": 40},
        )

        self.assertEqual(len(spy.inputs), 2)
        for payload in spy.inputs:
            self.assertEqual(set(payload.keys()), set(SUBGRAPH_INPUT_KEYS))
            self.assertNotIn("request", payload)
            self.assertNotIn("findings", payload)


class SupervisorGraphTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            build_research_subgraph()
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"M2/数据不可用：{exc}")

    def test_dispatch_all_steps(self):
        result = run_supervised("查 513050、518880 和已实现盈亏。")
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["steps_used"], 3)
        self.assertEqual(len(result["findings"]), 3)
        dispatch = [a for a in result["audit"] if a.startswith("supervisor:dispatch")]
        self.assertEqual(len(dispatch), 3)
        self.assertIn("synthesize", result["audit"])

    def test_step_limit_circuit_breaker(self):
        # 计划有多个标的，但 max_steps=1：执行一个 worker 后强制收尾。
        result = run_supervised(
            "查 513050、518880、513300、515390。", max_steps=1
        )
        self.assertTrue(result["truncated"])
        self.assertEqual(result["steps_used"], 1)
        self.assertEqual(len(result["findings"]), 1)
        self.assertIn("上限", result["final_report"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
