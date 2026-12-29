"""M6 跨天工作流离线测试（不调用 LLM、不联网）。

运行（在 agent_practice/ 根目录）：
  .venv/bin/python finance_coach/m6/test_m6.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

M6_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(M6_DIR))

import daily_workflow as wf  # noqa: E402


class DailyWorkflowTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_dir = self.tmp / "data"
        self.db_path = self.tmp / "finance.db"
        self.report_dir = self.tmp / "reports"
        shutil.copytree(wf.M0_DATA, self.data_dir)

    def tearDown(self):
        self._tmp.cleanup()

    def run_day(self, date, **kwargs):
        kwargs.setdefault("use_llm", False)
        kwargs.setdefault("trigger_type", "test")
        return wf.run_daily(
            date,
            data_dir=self.data_dir,
            db_path=self.db_path,
            report_dir=self.report_dir,
            **kwargs,
        )

    def _connect(self):
        return wf.finance_db.connect(self.db_path)

    def test_full_day_snapshot_matches_m0(self):
        result = self.run_day("2026-12-29")
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["summary_source"], "template")
        self.assertEqual(result["warnings"], [])

        conn = self._connect()
        try:
            snap = conn.execute(
                "SELECT * FROM daily_snapshots WHERE report_date='2026-12-29'"
            ).fetchone()
            self.assertIsNotNone(snap)
            self.assertAlmostEqual(snap["cash"], 95625.0, places=2)
            self.assertAlmostEqual(snap["realized_total"], 191.0, places=2)
            self.assertAlmostEqual(snap["unrealized_total"], 384.0, places=2)
            self.assertAlmostEqual(snap["total_assets"], 100575.0, places=2)
            self.assertEqual(snap["is_complete"], 1)

            report = conn.execute(
                "SELECT status, summary_source FROM daily_reports "
                "WHERE report_date='2026-12-29'"
            ).fetchone()
            self.assertEqual(report["status"], "success")
            self.assertEqual(report["summary_source"], "template")

            runs = conn.execute(
                "SELECT COUNT(*) AS n FROM daily_report_runs "
                "WHERE report_date='2026-12-29' AND status='success'"
            ).fetchone()
            self.assertEqual(runs["n"], 1)
        finally:
            conn.close()

        self.assertTrue((self.report_dir / "2026-12-29.md").exists())
        self.assertTrue((self.report_dir / "2026-12-29.json").exists())
        md = (self.report_dir / "2026-12-29.md").read_text(encoding="utf-8")
        self.assertIn("100,575.00", md)
        self.assertIn("不构成投资建议", md)

    def test_asof_before_second_buy_has_no_price(self):
        result = self.run_day("2026-12-10")
        self.assertEqual(result["status"], "success")
        self.assertTrue(any("缺少最新价" in w for w in result["warnings"]))

        conn = self._connect()
        try:
            snap = conn.execute(
                "SELECT * FROM daily_snapshots WHERE report_date='2026-12-10'"
            ).fetchone()
            self.assertEqual(snap["is_complete"], 0)
            self.assertIsNone(snap["total_assets"])
            self.assertAlmostEqual(snap["known_total_assets"], 92390.0, places=2)
            self.assertIn("518880", snap["missing_prices"])
        finally:
            conn.close()

        md = (self.report_dir / "2026-12-10.md").read_text(encoding="utf-8")
        self.assertIn("未取到", md)
        # 缺价时不能输出看似精确的完整总资产数值。
        self.assertIn("完整浮动盈亏与总资产：未取到", md)
        self.assertNotIn("100,575.00", md)

    def test_asof_after_sell_records_realized_pnl(self):
        result = self.run_day("2026-12-15")
        self.assertEqual(result["status"], "success")

        conn = self._connect()
        try:
            snap = conn.execute(
                "SELECT * FROM daily_snapshots WHERE report_date='2026-12-15'"
            ).fetchone()
            self.assertAlmostEqual(snap["cash"], 95625.0, places=2)
            self.assertAlmostEqual(snap["realized_total"], 191.0, places=2)
            self.assertEqual(snap["is_complete"], 0)

            import json
            positions = json.loads(snap["positions_json"])
            self.assertEqual(len(positions), 1)
            self.assertAlmostEqual(positions[0]["quantity"], 900.0, places=6)
            self.assertAlmostEqual(positions[0]["avg_cost"], 5.073333, places=4)
        finally:
            conn.close()

    def test_rerun_same_day_upserts_report_but_appends_run(self):
        self.run_day("2026-12-29")
        self.run_day("2026-12-29")

        conn = self._connect()
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM daily_reports "
                    "WHERE report_date='2026-12-29'"
                ).fetchone()["n"],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM daily_snapshots "
                    "WHERE report_date='2026-12-29'"
                ).fetchone()["n"],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM daily_report_runs "
                    "WHERE report_date='2026-12-29'"
                ).fetchone()["n"],
                2,
            )
        finally:
            conn.close()

    def test_summary_failure_falls_back_to_template(self):
        def bad_summarizer(_state):
            raise RuntimeError("模型超时")

        result = self.run_day("2026-12-29", summarizer=bad_summarizer)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["summary_source"], "template_fallback")
        self.assertTrue(any("降级模板" in w for w in result["warnings"]))

        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT summary_source FROM daily_reports "
                "WHERE report_date='2026-12-29'"
            ).fetchone()
            self.assertEqual(row["summary_source"], "template_fallback")
        finally:
            conn.close()

    def test_invalid_date_raises(self):
        with self.assertRaises(ValueError):
            self.run_day("2026/12/29")

    def test_sync_disabled_reuses_existing_db(self):
        self.run_day("2026-12-29")
        result = self.run_day("2026-12-15", sync_enabled=False)
        self.assertEqual(result["status"], "success")

        sync_steps = [s for s in result["steps"] if s["name"] == "sync"]
        self.assertEqual(len(sync_steps), 1)
        self.assertEqual(sync_steps[0]["status"], "skipped")

        conn = self._connect()
        try:
            snap = conn.execute(
                "SELECT cash FROM daily_snapshots WHERE report_date='2026-12-15'"
            ).fetchone()
            self.assertAlmostEqual(snap["cash"], 95625.0, places=2)
        finally:
            conn.close()

    def test_missing_account_records_failed_run(self):
        empty_dir = self.tmp / "empty_data"
        empty_dir.mkdir()
        result = wf.run_daily(
            "2026-12-29",
            data_dir=empty_dir,
            db_path=self.db_path,
            report_dir=self.report_dir,
            use_llm=False,
            trigger_type="test",
        )
        self.assertEqual(result["status"], "failed")
        self.assertIn("账户", result["error"])

        conn = self._connect()
        try:
            run = conn.execute(
                "SELECT status, error FROM daily_report_runs "
                "WHERE report_date='2026-12-29'"
            ).fetchone()
            self.assertEqual(run["status"], "failed")
            self.assertIsNotNone(run["error"])
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM daily_reports WHERE report_date='2026-12-29'"
                ).fetchone()
            )
        finally:
            conn.close()

    def test_list_and_get_report(self):
        self.run_day("2026-12-15")
        self.run_day("2026-12-29")

        rows = wf.list_reports(self.db_path)
        dates = [r["report_date"] for r in rows]
        self.assertEqual(dates, ["2026-12-29", "2026-12-15"])

        report = wf.get_report("2026-12-15", self.db_path)
        self.assertIsNotNone(report)
        self.assertIn("2026-12-15", report["report_md"])
        self.assertIsNone(wf.get_report("2020-01-01", self.db_path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
