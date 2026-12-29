"""F4 可靠性演示：重试、降级失败、崩溃幂等恢复、并发锁。

在 agent_practice/ 根目录运行：
    .venv/bin/python agent_flow/f4_reliability/demo.py

全部使用内存/临时 SQLite 与假行情、假外部 API，不访问网络、不调用模型。
"""
from __future__ import annotations

import sys
import tempfile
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
from retry import NonRetryableError, RetryableError  # noqa: E402

DATE = "2026-12-29"
HOLDINGS = {"513050": 500}
PRICES = {"513050": 0.868}
NO_SLEEP = lambda _d: None  # noqa: E731


def make_env(tmp: str, *, crash_first_publish: bool = False, max_attempts: int = 4):
    base = Path(tmp)
    store = ReliabilityStore(base / "agent.db")
    api = FakeReportApi(base / "external.db")
    saver = make_saver(base / "agent.db")

    def build(provider):
        return build_reliability_graph(
            store,
            api,
            price_provider=provider,
            max_attempts=max_attempts,
            base_delay=0.1,
            sleep=NO_SLEEP,
            crash_first_publish=crash_first_publish,
            checkpointer=saver,
        )

    return store, api, saver, build


def show(title: str, result: dict) -> None:
    print(f"\n== {title} ==")
    print("轨迹:", " -> ".join(result.get("audit", [])))
    print("状态:", result.get("final_status"))
    if result.get("error"):
        print("错误:", result["error"])
    if result.get("market_value") is not None:
        print("市值:", result["market_value"])
    if result.get("publish_result"):
        pr = result["publish_result"]
        print(
            "外部发布:",
            "幂等重放(未重复发送)" if pr.get("duplicate") else "首次发送",
        )


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        # 场景 1：行情前两次超时，第三次成功。
        store, api, saver, build = make_env(tmp)
        calls = {"n": 0}

        def flaky_then_ok(attempt):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RetryableError(f"行情超时({calls['n']})")
            return PRICES

        app = build(flaky_then_ok)
        show(
            "行情抖动：重试后成功",
            run_once(
                app, store, thread_id="s1", report_date=DATE, holdings=HOLDINGS
            ),
        )
        print("行情尝试次数:", calls["n"], "| 外部发送:", api.sent)
        close_saver(saver)
        api.close()
        store.close()

        # 场景 2：永久错误（未知代码），不重试。
        store, api, saver, build = make_env(tmp)

        def permanent(attempt):
            raise NonRetryableError("未知代码 999999")

        app = build(permanent)
        show(
            "永久错误：立即失败、不发布",
            run_once(
                app, store, thread_id="s2", report_date=DATE, holdings=HOLDINGS
            ),
        )
        close_saver(saver)
        api.close()
        store.close()

        # 场景 3：行情持续超时，重试耗尽。
        store, api, saver, build = make_env(tmp, max_attempts=3)

        def always_timeout(attempt):
            raise RetryableError("行情服务不可用")

        app = build(always_timeout)
        show(
            "重试耗尽：失败收尾、不发布",
            run_once(
                app, store, thread_id="s3", report_date=DATE, holdings=HOLDINGS
            ),
        )
        close_saver(saver)
        api.close()
        store.close()

        # 场景 4：外部发布“已提交但响应丢失”，断点续跑且不重复发送。
        store, api, saver, build = make_env(tmp, crash_first_publish=True)
        app = build(lambda attempt: PRICES)

        print("\n== 发布响应丢失：首次调用抛错 ==")
        try:
            run_once(app, store, thread_id="s4", report_date=DATE, holdings=HOLDINGS)
        except RetryableError as exc:
            print("预期异常:", exc)
        s4_key = report_idem_key("s4", DATE)
        print(
            "此时外部真实发送次数:",
            api.sent,
            "| s4 本地台账:",
            store.get_published_report(s4_key),
        )

        final = resume_after_crash(app, "s4")
        show("同 thread 断点续跑：幂等恢复", final)
        print(
            "恢复后外部发送次数:",
            api.sent,
            "| 外部请求次数(含幂等重试):",
            api.calls,
            "| s4 台账已落库:",
            store.get_published_report(s4_key) is not None,
        )
        close_saver(saver)
        api.close()
        store.close()

        # 场景 5：另一个 worker 持有租约，本实例跳过。
        store, api, saver, build = make_env(tmp)
        store.acquire_lease(f"daily-review:{DATE}", owner="worker-A", ttl_seconds=60)
        app = build(lambda attempt: PRICES)
        result = run_once(
            app, store, thread_id="s5", report_date=DATE, holdings=HOLDINGS
        )
        print("\n== 并发触发：租约被占用 ==")
        print("结果:", result)
        close_saver(saver)
        api.close()
        store.close()


if __name__ == "__main__":
    main()
