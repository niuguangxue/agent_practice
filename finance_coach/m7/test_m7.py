"""M7 Web 层离线测试：用 M0 标准夹具 + 临时目录，不调用真实 LLM。

运行（在 agent_practice/ 根目录）：
  .venv/bin/python finance_coach/m7/test_m7.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

M7_DIR = Path(__file__).resolve().parent
M6_DIR = M7_DIR.parent / "m6"
sys.path.insert(0, str(M7_DIR))
sys.path.insert(0, str(M6_DIR))

from fastapi.testclient import TestClient  # noqa: E402

import daily_workflow as wf  # noqa: E402
from web_app import create_app  # noqa: E402


class M7WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="m7_test_"))
        self.data_dir = self.tmp / "data"
        self.report_dir = self.tmp / "reports"
        self.db_path = self.tmp / "finance.db"
        shutil.copytree(wf.M0_DATA, self.data_dir)

        self.app = create_app(
            data_dir=self.data_dir,
            db_path=self.db_path,
            report_dir=self.report_dir,
        )
        self.client = TestClient(self.app)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_empty_reports(self):
        resp = self.client.get("/api/reports")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), [])

    def test_02_run_sync_and_fetch(self):
        resp = self.client.post("/api/run", json={"date": "2026-12-29", "use_llm": False})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["report_date"], "2026-12-29")

        listing = self.client.get("/api/reports").json()
        self.assertEqual(len(listing), 1)

        detail = self.client.get("/api/reports/2026-12-29")
        self.assertEqual(detail.status_code, 200)
        md = detail.json()["report_md"]
        # M0 夹具：12-29 价 5.50，总资产 100575.00
        self.assertIn("100,575.00", md)

    def test_03_sse_stream_emits_steps_and_done(self):
        with self.client.stream(
            "GET", "/api/run/stream?date=2026-12-29&use_llm=0"
        ) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers["content-type"])
            text = "".join(resp.iter_text())

        self.assertIn("event: step", text)
        self.assertIn("compute_snapshot", text)
        self.assertIn("persist_report", text)
        self.assertIn("event: done", text)
        self.assertIn('"status": "success"', text)

    def test_04_report_404_and_bad_date_400(self):
        self.assertEqual(self.client.get("/api/reports/2026-01-01").status_code, 404)
        bad = self.client.get("/api/reports/not-a-date")
        self.assertEqual(bad.status_code, 400)

        bad_run = self.client.post("/api/run", json={"date": "2026-13-99"})
        self.assertEqual(bad_run.status_code, 400)

    def test_05_runs_history(self):
        self.client.post("/api/run", json={"date": "2026-12-29", "use_llm": False})
        runs = self.client.get("/api/runs").json()
        self.assertGreaterEqual(len(runs), 1)
        self.assertEqual(runs[0]["report_date"], "2026-12-29")
        self.assertIsInstance(runs[0]["steps"], list)
        self.assertTrue(any(s["name"] == "compute_snapshot" for s in runs[0]["steps"]))

    def test_06_on_event_callback(self):
        events = []
        result = wf.run_daily(
            "2026-12-29",
            data_dir=self.data_dir,
            db_path=self.db_path,
            report_dir=self.report_dir,
            use_llm=False,
            on_event=events.append,
        )
        self.assertEqual(result["status"], "success")
        names = [e["name"] for e in events]
        self.assertIn("compute_snapshot", names)
        self.assertIn("persist_report", names)
        # 每个事件都是标准步骤结构
        for e in events:
            self.assertTrue({"name", "status", "detail", "duration_ms"} <= set(e))

    def test_07_index_page(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.headers["content-type"])
        self.assertIn("持仓复盘台", resp.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
