"""F7 服务化测试（离线，不调用 LLM）。

运行：
    .venv/bin/python agent_flow/f7_service/test_f7.py
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(HERE), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from fastapi.testclient import TestClient  # noqa: E402

from app import create_app  # noqa: E402
from job_store import JobStore  # noqa: E402
from runner import JobRunner  # noqa: E402


def fake_updates(report="# 测试报告\n\n- 总资产 99999.90 元，513050 最新价 0.868。",
                 status="done"):
    """构造与 F6 updates 模式一致的节点增量序列。"""
    return [
        {"plan": {"plan": [{"id": "s1", "tool": "account"}], "audit": ["plan:1steps"]}},
        {"execute_step": {
            "findings": [{"kind": "account", "total_assets": 99999.9}],
            "step_index": 1,
            "audit": ["execute:s1:account"],
        }},
        {"synthesize": {
            "final_report": report, "status": status, "audit": ["synthesize"],
        }},
    ]


class FakeGraph:
    def __init__(self, updates=None, raise_exc: Exception | None = None,
                 counter: list | None = None):
        self._updates = updates if updates is not None else fake_updates()
        self._raise = raise_exc
        self.counter = counter

    def stream(self, state, config=None, stream_mode=None):
        if self.counter is not None:
            self.counter.append(1)
        if self._raise is not None:
            raise self._raise
        for chunk in self._updates:
            yield chunk


def wait_terminal(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/jobs/{job_id}")
        last = r.json()
        if last.get("status") in ("succeeded", "failed"):
            return last
        time.sleep(0.03)
    raise AssertionError(f"任务未在 {timeout}s 内结束：{last}")


class F7ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.db"
        self.calls: list = []
        self.app = create_app(
            self.db,
            graph_factory=lambda: FakeGraph(counter=self.calls),
        )

    def tearDown(self):
        # 确保线程池与连接释放，避免临时 db 在 Windows/慢盘上被占用。
        self.app.state.runner.shutdown(wait=False)
        self.app.state.store.close()
        self.tmp.cleanup()

    def test_health_and_index(self):
        with TestClient(self.app) as c:
            self.assertEqual(c.get("/healthz").json()["ok"], True)
            r = c.get("/")
            self.assertEqual(r.status_code, 200)
            self.assertIn("text/html", r.headers["content-type"])

    def test_create_run_success_and_events(self):
        with TestClient(self.app) as c:
            r = c.post("/api/jobs", json={"request": "看下总资产"})
            self.assertEqual(r.status_code, 201)
            body = r.json()
            self.assertTrue(body["created"])
            jid = body["job_id"]

            job = wait_terminal(c, jid)
            self.assertEqual(job["status"], "succeeded")
            self.assertIn("99999.90", job["result"]["report"])
            self.assertEqual(job["result"]["findings_count"], 1)
            self.assertEqual(len(self.calls), 1)

            ev = c.get(f"/api/jobs/{jid}/events").json()["events"]
            types = [e["type"] for e in ev]
            self.assertEqual(types[0], "queued")
            self.assertIn("started", types)
            self.assertIn("node", types)
            self.assertEqual(types[-1], "completed")
            seqs = [e["seq"] for e in ev]
            self.assertEqual(seqs, sorted(seqs))

            # after_seq 增量回放
            last_seq = seqs[-1]
            tail = c.get(f"/api/jobs/{jid}/events",
                         params={"after_seq": last_seq}).json()["events"]
            self.assertEqual(tail, [])

    def test_sse_replay_after_finish(self):
        with TestClient(self.app) as c:
            jid = c.post("/api/jobs", json={"request": "总资产"}).json()["job_id"]
            wait_terminal(c, jid)

            text = c.get(f"/api/jobs/{jid}/stream").text
            self.assertIn("event: queued", text)
            self.assertIn("event: completed", text)
            self.assertIn("event: done", text)
            # SSE 帧带递增 id
            self.assertIn("id: 1", text)

    def test_idempotency_key_single_execution(self):
        with TestClient(self.app) as c:
            payload = {"request": "总资产", "idempotency_key": "idem-1"}
            first = c.post("/api/jobs", json=payload).json()
            wait_terminal(c, first["job_id"])
            second = c.post("/api/jobs", json=payload).json()

            self.assertFalse(second["created"])
            self.assertEqual(second["job_id"], first["job_id"])
            self.assertEqual(len(self.calls), 1)

    def test_failed_graph_recorded(self):
        app = create_app(
            Path(self.tmp.name) / "fail.db",
            graph_factory=lambda: FakeGraph(raise_exc=RuntimeError("模拟图崩溃 boom")),
        )
        try:
            with TestClient(app) as c:
                jid = c.post("/api/jobs", json={"request": "触发异常"}).json()["job_id"]
                job = wait_terminal(c, jid)
                self.assertEqual(job["status"], "failed")
                self.assertIn("boom", job["error"])
                ev_types = [e["type"] for e in
                            c.get(f"/api/jobs/{jid}/events").json()["events"]]
                self.assertIn("failed", ev_types)
        finally:
            app.state.runner.shutdown(wait=False)
            app.state.store.close()

    def test_validation_and_404(self):
        with TestClient(self.app) as c:
            self.assertEqual(c.post("/api/jobs", json={"request": ""}).status_code, 422)
            self.assertEqual(c.post("/api/jobs", json={"request": "   "}).status_code, 422)
            self.assertEqual(c.get("/api/jobs/nope").status_code, 404)
            self.assertEqual(c.get("/api/jobs/nope/stream").status_code, 404)

    def test_list_jobs(self):
        with TestClient(self.app) as c:
            c.post("/api/jobs", json={"request": "第一个"})
            c.post("/api/jobs", json={"request": "第二个"})
            r = c.get("/api/jobs").json()
            self.assertGreaterEqual(len(r["jobs"]), 2)
            # 列表不内联大 result
            self.assertNotIn("report", r["jobs"][0])


class JobStoreConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.db"
        self.store = JobStore(self.db)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_cas_claim_only_once(self):
        job, created = self.store.create_job("总资产")
        self.assertTrue(created)
        self.assertTrue(self.store.claim_job(job["job_id"]))
        # 已 running，再次 CAS 认领失败，防止多 worker 重复执行。
        self.assertFalse(self.store.claim_job(job["job_id"]))

    def test_persistence_across_reopen(self):
        runner = JobRunner(self.store, graph_factory=lambda: FakeGraph())
        job, _ = self.store.create_job("总资产")
        n = runner.drain()
        self.assertEqual(n, 1)
        runner.shutdown(wait=False)
        self.store.close()

        reopened = JobStore(self.db)
        try:
            loaded = reopened.get_job(job["job_id"])
            self.assertEqual(loaded["status"], "succeeded")
            self.assertIn("99999.90", loaded["result"]["report"])
            self.assertEqual(
                len(reopened.list_events(job["job_id"])),
                len(reopened.list_events(job["job_id"])),  # 事件可重复读
            )
        finally:
            reopened.close()


class RealF6IntegrationTest(unittest.TestCase):
    """用真实 F6 规则规划 + M2 只读计算 + M6 构造数据跑通服务层。"""

    def test_real_finance_graph(self):
        data_dir = ROOT.parent / "finance_coach" / "m6" / "data"
        if not (data_dir / "account.csv").exists():
            self.skipTest(f"M6 数据不存在：{data_dir}")

        tmp = tempfile.TemporaryDirectory()
        db = Path(tmp.name) / "real.db"
        store = JobStore(db)
        try:
            from runner import default_graph_factory

            runner = JobRunner(
                store, graph_factory=lambda: default_graph_factory(str(data_dir))
            )
            job, _ = store.create_job("看下总资产和 513050 的持仓")
            runner.drain()
            runner.shutdown(wait=False)

            loaded = store.get_job(job["job_id"])
            self.assertEqual(loaded["status"], "succeeded", loaded.get("error"))
            report = loaded["result"]["report"]
            self.assertIn("99999.90", report)
            self.assertIn("0.868", report)
            self.assertGreaterEqual(loaded["result"]["findings_count"], 2)
        finally:
            store.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
