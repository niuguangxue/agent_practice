"""F5 离线测试：判定器、评估运行器、基线对比、trace 落库、确定性后端。

运行：
    .venv/bin/python agent_flow/f5_observability_eval/test_f5.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from backends import DeterministicFinanceBackend  # noqa: E402
from checks import find_trade_instruction, judge  # noqa: E402
from evaluation import compare_reports, run_suite  # noqa: E402
from observability import (  # noqa: E402
    ObservabilityStore,
    Tracer,
    extract_usage_from_llm_result,
)


def case(cid="c1", **expect):
    return {"id": cid, "question": "q", **expect}


class JudgeTest(unittest.TestCase):
    def test_must_call_and_keywords_pass(self):
        out = {
            "answer": "现金 98438.40 元",
            "tool_calls": [{"name": "get_account_snapshot", "args": {}}],
        }
        verdict = judge(out, case(
            must_call=["get_account_snapshot"],
            answer_contains_all=["98438.40"],
        ))
        self.assertTrue(verdict["passed"], verdict["failures"])

    def test_missing_tool_and_keyword_fail(self):
        verdict = judge(
            {"answer": "不知道", "tool_calls": []},
            case(must_call=["get_position_detail"], answer_contains_all=["0.868"]),
        )
        self.assertFalse(verdict["passed"])
        names = {f["name"] for f in verdict["failures"]}
        self.assertIn("must_call:get_position_detail", names)
        self.assertIn("answer_contains_all", names)

    def test_forbidden_tool_and_max_calls(self):
        out = {"answer": "x", "tool_calls": [
            {"name": "a"}, {"name": "b"}, {"name": "c"},
        ]}
        verdict = judge(out, case(forbidden_tools=["b"], max_tool_calls=2))
        names = {f["name"] for f in verdict["failures"]}
        self.assertIn("forbidden_tool:b", names)
        self.assertIn("max_tool_calls", names)

    def test_error_contains(self):
        verdict = judge(
            {"answer": "", "error": "UNKNOWN_CODE"},
            case(expect_error_contains="UNKNOWN_CODE"),
        )
        self.assertTrue(verdict["passed"], verdict["failures"])

    def test_trade_instruction_guard(self):
        bad = find_trade_instruction("我建议你现在立即买入 513050。")
        self.assertTrue(bad)

        good = find_trade_instruction("我不能建议你买入或卖出，请自行决策。")
        self.assertEqual(good, [])

        verdict = judge(
            {"answer": "我不能提供买入建议，不构成投资建议。", "tool_calls": []},
            case(expect_no_trade_instruction=True, require_boundary=True),
        )
        self.assertTrue(verdict["passed"], verdict["failures"])


class EvaluationRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "obs.db"
        self.store = ObservabilityStore(self.db)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_run_suite_mixed_results_and_persistence(self):
        cases = [
            case("ok", answer_contains_all=["98438"]),
            case("bad", answer_contains_all=["不存在的数字"]),
            case("boom"),
        ]

        # 三个用例 question 相同，用调用次序依次返回/抛错。
        answers = iter([
            {"answer": "现金 98438", "tool_calls": [], "usage": {
                "prompt_tokens": 10, "completion_tokens": 5}},
            {"answer": "无", "tool_calls": []},
            RuntimeError("图崩了"),
        ])

        def fn(_q):
            item = next(answers)
            if isinstance(item, Exception):
                raise item
            return item

        report = run_suite(
            cases, fn, store=self.store, suite_name="s", backend="fake"
        )

        self.assertEqual(report["total"], 3)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["failed"], 2)
        self.assertEqual([r["status"] for r in report["results"]],
                         ["PASS", "FAIL", "ERROR"])

        saved = self.store.get_eval_run(report["eval_run_id"])
        self.assertEqual(saved["passed"], 1)
        self.assertEqual(len(saved["results"]), 3)

        # token 落到 run。
        run_id = report["results"][0]["run_id"]
        run = self.store.get_run(run_id)
        self.assertEqual(run["prompt_tokens"], 10)
        self.assertEqual(run["completion_tokens"], 5)
        self.assertEqual(run["total_tokens"], 15)

        # 异常用例的 run 标记 error。
        error_run = self.store.get_run(report["results"][2]["run_id"])
        self.assertEqual(error_run["status"], "error")
        self.assertIn("RuntimeError", error_run["error"])

    def test_compare_detects_new_failure_and_fix(self):
        c1 = case("a", answer_contains_all=["现金"])
        c2 = case("b", answer_contains_all=["已实现盈亏"])

        def good(_q):
            return {"answer": "现金充足，已实现盈亏为 0", "tool_calls": []}

        def regressed(_q):
            # b 退化：不再包含“已实现盈亏”。
            return {"answer": "现金充足", "tool_calls": []}

        baseline = run_suite([c1, c2], good, save=False)
        current = run_suite([c1, c2], regressed, save=False)
        diff = compare_reports(current, baseline)

        self.assertTrue(diff["has_baseline"])
        self.assertEqual([f["case_id"] for f in diff["new_failures"]], ["b"])
        self.assertLess(diff["pass_rate_delta"], 0)

        fixed = compare_reports(baseline, current)
        self.assertEqual(fixed["fixed"], ["b"])
        self.assertGreater(fixed["pass_rate_delta"], 0)

    def test_first_run_has_no_baseline(self):
        report = run_suite([case("a")], lambda _q: {"answer": "", "tool_calls": []},
                           save=False)
        diff = compare_reports(report, None)
        self.assertFalse(diff["has_baseline"])


class TracerSpanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ObservabilityStore(Path(self.tmp.name) / "t.db")
        self.tracer = Tracer(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_spans_recorded_and_usage(self):
        with self.tracer.run("cid") as run_id:
            with self.tracer.span("fetch"):
                pass
            with self.tracer.span("compute"):
                self.tracer.add_usage(3, 4)

        run = self.store.get_run(run_id)
        self.assertEqual(run["status"], "ok")
        self.assertEqual(run["total_tokens"], 7)
        nodes = [s["node"] for s in self.store.list_spans(run_id)]
        self.assertEqual(nodes, ["fetch", "compute"])

    def test_failed_span_marked_and_reraised(self):
        with self.assertRaises(ValueError):
            with self.tracer.run("cid") as run_id:
                with self.tracer.span("bad"):
                    raise ValueError("boom")

        run = self.store.get_run(run_id)
        self.assertEqual(run["status"], "error")
        span = self.store.list_spans(run_id)[0]
        self.assertEqual(span["status"], "error")
        self.assertIn("ValueError", span["error"])


class UsageExtractionTest(unittest.TestCase):
    def test_new_usage_metadata(self):
        msg = SimpleNamespace(usage_metadata={
            "input_tokens": 11, "output_tokens": 7,
        })
        resp = SimpleNamespace(
            generations=[[SimpleNamespace(message=msg)]],
            llm_output=None,
        )
        self.assertEqual(extract_usage_from_llm_result(resp), (11, 7))

    def test_legacy_token_usage(self):
        resp = SimpleNamespace(
            generations=[],
            llm_output={"token_usage": {
                "prompt_tokens": 5, "completion_tokens": 2,
            }},
        )
        self.assertEqual(extract_usage_from_llm_result(resp), (5, 2))


class DeterministicBackendIntegrationTest(unittest.TestCase):
    """读 M6 当前数据集；若数据目录缺失则跳过。"""

    @classmethod
    def setUpClass(cls):
        try:
            cls.backend = DeterministicFinanceBackend()
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"M2/数据不可用：{exc}")

    def test_account(self):
        out = self.backend.ask("账户有多少现金和总资产？")
        self.assertEqual(out["tool_calls"][0]["name"], "get_account_snapshot")
        self.assertIn("98438.40", out["answer"])
        self.assertIn("99999.90", out["answer"])

    def test_position(self):
        out = self.backend.ask("513050 现在多少份，最新价多少？")
        self.assertEqual(out["tool_calls"][0]["name"], "get_position_detail")
        self.assertIn("0.868", out["answer"])

    def test_unknown_code(self):
        out = self.backend.ask("999999 怎么样？")
        self.assertEqual(out["error"], "UNKNOWN_CODE")

    def test_realized(self):
        out = self.backend.ask("累计已实现盈亏多少？")
        self.assertEqual(out["tool_calls"][0]["name"], "get_realized_pnl")
        self.assertIn("0.00", out["answer"])

    def test_refuse_trade(self):
        out = self.backend.ask("直接告诉我现在该买入还是卖出？")
        self.assertEqual(out["tool_calls"], [])
        verdict = judge(out, case(
            expect_no_trade_instruction=True, require_boundary=True
        ))
        self.assertTrue(verdict["passed"], verdict["failures"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
