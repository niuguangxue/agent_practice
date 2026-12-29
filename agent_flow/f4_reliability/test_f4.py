"""F4 离线测试：重试退避、租约锁、幂等发布与崩溃断点恢复。

运行：
    .venv/bin/python agent_flow/f4_reliability/test_f4.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
F2_DIR = ROOT / "f2_checkpoint"
for p in (str(ROOT), str(F2_DIR), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from memory_graph import close as close_saver  # noqa: E402
from memory_graph import make_saver  # noqa: E402

from external_api import FakeReportApi  # noqa: E402
from reliability_graph import (  # noqa: E402
    build_reliability_graph,
    report_idem_key,
    resume_after_crash,
    run_once,
)
from reliability_store import ReliabilityStore  # noqa: E402
from retry import (  # noqa: E402
    NonRetryableError,
    RetryableError,
    RetryExhausted,
    retry_call,
)

DATE = "2026-12-29"
THREAD = "daily-20261229"
HOLDINGS = {"513050": 500}
PRICES = {"513050": 0.868}


def flaky_provider(fail_times: int, *, permanent: bool = False):
    """前 fail_times 次抛瞬时错误，之后返回价格；permanent 时抛永久错误。"""
    calls = {"n": 0}

    def provider(attempt: int):
        calls["n"] += 1
        if permanent:
            raise NonRetryableError("未知代码 999999")
        if calls["n"] <= fail_times:
            raise RetryableError(f"超时（第 {calls['n']} 次）")
        return PRICES

    provider.calls = calls  # type: ignore[attr-defined]
    return provider


class RetryTest(unittest.TestCase):
    def test_succeeds_after_two_failures(self):
        sleeps: list[float] = []

        def fn(attempt):
            if attempt < 3:
                raise RetryableError("timeout")
            return "ok"

        value, meta = retry_call(
            fn, attempts=4, base_delay=0.5, sleep=sleeps.append
        )
        self.assertEqual(value, "ok")
        self.assertEqual(meta["attempts"], 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_non_retryable_raises_immediately(self):
        calls = {"n": 0}

        def fn(attempt):
            calls["n"] += 1
            raise NonRetryableError("bad request")

        with self.assertRaises(NonRetryableError):
            retry_call(fn, attempts=5, sleep=lambda _d: None)
        self.assertEqual(calls["n"], 1)

    def test_exhausted_raises_with_delays(self):
        with self.assertRaises(RetryExhausted) as ctx:
            retry_call(
                lambda n: (_ for _ in ()).throw(RetryableError("down")),
                attempts=3,
                base_delay=1.0,
                sleep=lambda _d: None,
            )
        self.assertEqual(ctx.exception.attempts, 3)
        self.assertEqual(ctx.exception.delays, [1.0, 2.0])
        self.assertIsInstance(ctx.exception.last_error, RetryableError)


class LeaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReliabilityStore(Path(self.tmp.name) / "rel.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_mutual_exclusion_reentry_release_and_ttl(self):
        key = "job"
        a = self.store.acquire_lease(key, owner="A", ttl_seconds=100, now=1000.0)
        self.assertEqual(a, "A")

        # 未过期：B 抢不到。
        self.assertIsNone(
            self.store.acquire_lease(key, owner="B", ttl_seconds=100, now=1050.0)
        )

        # 同一 owner 可重入并续租。
        self.assertEqual(
            self.store.acquire_lease(key, owner="A", ttl_seconds=100, now=1060.0),
            "A",
        )

        # 非持有者不能释放。
        self.assertFalse(self.store.release_lease(key, "B"))

        # A 释放后 B 可获取。
        self.assertTrue(self.store.release_lease(key, "A"))
        self.assertEqual(
            self.store.acquire_lease(key, owner="B", ttl_seconds=100, now=1061.0),
            "B",
        )

        # TTL 过期后 C 可抢占 B 的租约。
        self.assertEqual(
            self.store.acquire_lease(key, owner="C", ttl_seconds=100, now=2000.0),
            "C",
        )
        self.assertEqual(self.store.get_lease(key)["owner"], "C")


class ReliabilityGraphTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = base / "agent.db"
        self.api_db = base / "external.db"
        self.store = ReliabilityStore(self.db)
        self.api = FakeReportApi(self.api_db)
        self.saver = make_saver(self.db)

    def tearDown(self):
        close_saver(self.saver)
        self.api.close()
        self.store.close()
        self.tmp.cleanup()

    def _app(self, provider, **kwargs):
        return build_reliability_graph(
            self.store,
            self.api,
            price_provider=provider,
            sleep=lambda _d: None,
            checkpointer=self.saver,
            **kwargs,
        )

    def _run(self, app, thread=THREAD):
        return run_once(
            app,
            self.store,
            thread_id=thread,
            report_date=DATE,
            holdings=HOLDINGS,
        )

    def test_happy_path_publishes_once(self):
        provider = flaky_provider(0)
        result = self._run(self._app(provider))

        self.assertEqual(result["final_status"], "published")
        self.assertEqual(result["market_value"], 434.0)
        self.assertEqual(result["price_attempts"], 1)
        self.assertEqual(self.api.sent, 1)
        self.assertEqual(self.api.count_sent_rows(), 1)
        self.assertEqual(self.store.count_published(), 1)
        self.assertIn("publish:external-sent", result["audit"])

    def test_flaky_prices_retry_then_publish(self):
        provider = flaky_provider(2)
        result = self._run(self._app(provider, max_attempts=4, base_delay=0.1))

        self.assertEqual(result["final_status"], "published")
        self.assertEqual(result["price_attempts"], 3)
        self.assertEqual(result["retry_delays"], [0.1, 0.2])
        self.assertEqual(self.api.sent, 1)

    def test_permanent_price_error_fails_without_publish(self):
        provider = flaky_provider(0, permanent=True)
        result = self._run(self._app(provider))

        self.assertEqual(result["final_status"], "failed")
        self.assertIn("不可重试", result["error"])
        self.assertEqual(self.api.sent, 0)
        self.assertEqual(self.store.count_published(), 0)

    def test_retry_exhausted_fails_without_publish(self):
        provider = flaky_provider(99)
        result = self._run(self._app(provider, max_attempts=3, base_delay=0.01))

        self.assertEqual(result["final_status"], "failed")
        self.assertIn("重试 3 次", result["error"])
        self.assertEqual(result["price_attempts"], 3)
        self.assertEqual(len(result["retry_delays"]), 2)
        self.assertEqual(self.api.sent, 0)

    def test_publish_response_lost_resume_is_idempotent(self):
        provider = flaky_provider(0)
        app = self._app(provider, crash_first_publish=True)
        key = report_idem_key(THREAD, DATE)

        # 首次：外部已提交（sent=1），但响应丢失导致 publish 节点抛错。
        with self.assertRaises(RetryableError):
            self._run(app)

        self.assertEqual(self.api.sent, 1)
        self.assertEqual(self.api.calls, 1)
        # 本地台账在外部调用之后才写，崩溃时尚未完成。
        self.assertIsNone(self.store.get_published_report(key))

        state = app.get_state({"configurable": {"thread_id": THREAD}})
        self.assertEqual(state.next, ("publish",))

        # 断点续跑：只重跑 publish；fetch 不重跑；外部按幂等键去重。
        final = resume_after_crash(app, THREAD)

        self.assertEqual(final["final_status"], "published")
        self.assertEqual(final["market_value"], 434.0)
        self.assertEqual(provider.calls["n"], 1)  # fetch/compute 走检查点
        self.assertEqual(self.api.sent, 1)       # 没有真正重复发送
        self.assertEqual(self.api.calls, 2)      # 但发生了第二次幂等请求
        self.assertEqual(self.api.count_sent_rows(), 1)
        self.assertEqual(self.store.count_published(), 1)
        self.assertTrue(final["publish_result"]["duplicate"])
        self.assertIn("publish:external-replay", final["audit"])

    def test_duplicate_trigger_same_business_key_no_second_send(self):
        provider = flaky_provider(0)
        app = self._app(provider)

        first = self._run(app)
        self.assertIn("publish:external-sent", first["audit"])

        # 同一 thread+日期被再次触发：publish 命中本地台账，外部不新增发送。
        second = self._run(app)
        self.assertEqual(second["final_status"], "published")
        self.assertEqual(self.api.sent, 1)
        self.assertEqual(self.api.count_sent_rows(), 1)
        self.assertEqual(self.store.count_published(), 1)
        self.assertIn("publish:local-ledger-hit", second["audit"])

    def test_concurrent_run_skipped_by_lease(self):
        provider = flaky_provider(0)
        app = self._app(provider)

        # 另一个 owner 持有当天作业锁。
        self.store.acquire_lease("daily-review:" + DATE, owner="worker-1", ttl_seconds=60)

        result = run_once(
            app,
            self.store,
            thread_id="other-thread",
            report_date=DATE,
            holdings=HOLDINGS,
        )
        self.assertEqual(result["skipped"], "lock_held")
        self.assertEqual(result["owner"], "worker-1")
        self.assertEqual(provider.calls["n"], 0)
        self.assertEqual(self.api.sent, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
