"""F3 离线测试：interrupt 暂停 / approve / reject / edit / 跨连接恢复。

使用临时 SQLite、内存假快照，不调用真实模型与网络。
运行：
    .venv/bin/python agent_flow/f3_hitl/test_f3.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
F2_DIR = ROOT / "f2_checkpoint"
for path in (str(ROOT), str(F2_DIR), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

from common.task_store import (  # noqa: E402
    APPROVED,
    PENDING,
    PUBLISHED,
    REJECTED,
    TaskStore,
)
from memory_graph import close as close_saver  # noqa: E402
from memory_graph import make_saver  # noqa: E402

from approval_graph import (  # noqa: E402
    apply_price_overrides,
    build_approval_graph,
    get_pending_payload,
    resume_with_decision,
    start_review,
    task_id_for,
)

DATE = "2026-12-29"
THREAD = "t-price"
CODE = "513050"


def fake_snapshot_wrong_price() -> dict:
    # 模拟异常报价 1.04（正确约 0.868），现金与单持仓仅用于验证重算自洽。
    return {
        "ok": True,
        "cash": 98438.4,
        "total_assets": 98958.4,
        "unrealized_pnl_total": 519.5,
        "positions": [
            {
                "code": CODE,
                "name": "中概互联",
                "quantity": 500,
                "cost_amount": 434.5,
                "last_price": 1.04,
                "market_value": 520.0,
                "unrealized_pnl": 85.5,
            }
        ],
    }


class F3HitlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "agent_flow.db"
        self.store = TaskStore(self.db)
        self.saver = make_saver(self.db)
        self.calls = 0

        def provider(data_dir=None):
            self.calls += 1
            return fake_snapshot_wrong_price()

        self.provider = provider
        self.app = self._compile(self.saver)

    def _compile(self, saver):
        return build_approval_graph(
            self.store,
            snapshot_provider=self.provider,
            checkpointer=saver,
        )

    def tearDown(self):
        close_saver(self.saver)
        self.store.close()
        self.tmp.cleanup()

    def _start_with_jump(self, thread=THREAD, jumps=None):
        jumps = jumps if jumps is not None else {CODE: 0.197}
        return start_review(
            self.app,
            thread_id=thread,
            report_date=DATE,
            price_jumps=jumps,
        )

    def test_no_risk_auto_publishes(self):
        result = self._start_with_jump(thread="t-clean", jumps={})
        self.assertEqual(result["final_status"], "published")
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.store.list_pending(), [])

    def test_risk_pauses_and_creates_pending_task(self):
        result = self._start_with_jump()
        # 暂停时没有最终状态，且审批节点之后的 publish 未执行。
        self.assertNotEqual(result.get("final_status"), "published")
        self.assertNotIn("publish", result.get("audit", []))

        state = self.app.get_state({"configurable": {"thread_id": THREAD}})
        self.assertTrue(state.next)  # 停在 approval_gate

        payload = get_pending_payload(self.app, THREAD)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["report_date"], DATE)
        self.assertTrue(any(r["type"] == "PRICE_JUMP" for r in payload["risks"]))

        pending = self.store.list_pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["task_id"], task_id_for(THREAD, DATE))
        self.assertEqual(pending[0]["status"], PENDING)

    def test_approve_resumes_and_does_not_rerun_load(self):
        self._start_with_jump()
        self.assertEqual(self.calls, 1)

        final = resume_with_decision(
            self.app, THREAD,
            {"action": "approve", "note": "已核对，保留该价格"},
        )

        self.assertEqual(final["final_status"], "published")
        self.assertIn("publish", final["audit"])
        # 前置 load_snapshot 由检查点恢复，不应再次调用数据提供者。
        self.assertEqual(self.calls, 1)

        task = self.store.get(task_id_for(THREAD, DATE))
        self.assertEqual(task["status"], PUBLISHED)
        self.assertEqual(task["decision"]["action"], "approve")

    def test_reject_ends_without_publish(self):
        self._start_with_jump(thread="t-rej")
        final = resume_with_decision(
            self.app, "t-rej",
            {"action": "reject", "reason": "价格异常，退回核对"},
        )
        self.assertEqual(final["final_status"], "rejected")
        self.assertNotIn("published_report", final)

        task = self.store.get(task_id_for("t-rej", DATE))
        self.assertEqual(task["status"], REJECTED)

    def test_edit_price_recalculates_before_publish(self):
        self._start_with_jump(thread="t-edit")
        final = resume_with_decision(
            self.app, "t-edit",
            {
                "action": "edit",
                "note": "更正为收盘价 0.868",
                "price_overrides": {CODE: 0.868},
            },
        )

        self.assertEqual(final["final_status"], "published")
        report = final["published_report"]
        pos = report["positions"][0]
        self.assertEqual(pos["last_price"], 0.868)
        self.assertEqual(pos["market_value"], 434.0)
        self.assertEqual(pos["unrealized_pnl"], -0.5)
        # 单持仓：总资产 = 现金 + 市值。
        self.assertEqual(report["total_assets"], 98438.4 + 434.0)
        self.assertEqual(report["corrections"], {CODE: 0.868})

        task = self.store.get(task_id_for("t-edit", DATE))
        self.assertEqual(task["status"], PUBLISHED)

    def test_resume_after_new_connection(self):
        self._start_with_jump(thread="t-restart")
        # 模拟进程退出：关闭检查点连接和审批表连接。
        close_saver(self.saver)
        self.store.close()

        saver2 = make_saver(self.db)
        store2 = TaskStore(self.db)
        app2 = build_approval_graph(
            store2, snapshot_provider=self.provider, checkpointer=saver2
        )
        try:
            pending = store2.list_pending()
            self.assertEqual(len(pending), 1)

            final = resume_with_decision(
                app2, "t-restart", {"action": "approve", "note": "重启后批准"}
            )
            self.assertEqual(final["final_status"], "published")
        finally:
            close_saver(saver2)
            store2.close()

    def test_apply_price_overrides_pure_function(self):
        snap = fake_snapshot_wrong_price()
        out = apply_price_overrides(snap, {CODE: 0.9})
        self.assertEqual(out["positions"][0]["market_value"], 450.0)
        self.assertEqual(out["positions"][0]["unrealized_pnl"], 15.5)
        # 不改原对象。
        self.assertEqual(snap["positions"][0]["last_price"], 1.04)


if __name__ == "__main__":
    unittest.main(verbosity=2)
