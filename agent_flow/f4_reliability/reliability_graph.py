"""F4 可靠性工作流：重试退避 + 幂等发布 + 检查点重放 + 并发租约。

图结构：

    START -> fetch_prices ──成功──> compute -> publish -> END
                  │
                  └─永久错误/重试耗尽─> END（final_status=failed）

关键时序（发布节点“响应丢失”崩溃恢复）：

1. publish 调外部 API，外部已落库但返回超时 -> 节点抛错，检查点停在 publish；
2. 用同一 thread 执行 ``invoke(None, config)``，只重跑 publish；
3. publish 用同一个确定性幂等键再请求，外部 API 去重，不重复发送；
4. 本地发布台账写入，图完成。

并发保护在图外：``run_once`` 先用 SQLite 租约抢锁，抢不到说明已有实例在跑，
直接跳过（模拟 cron 重复触发 / 多 worker）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Any, Callable, TypedDict

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langgraph.graph import END, START, StateGraph  # noqa: E402

from external_api import FakeReportApi  # noqa: E402
from reliability_store import ReliabilityStore, new_owner  # noqa: E402
from retry import (  # noqa: E402
    NonRetryableError,
    RetryExhausted,
    retry_call,
)


def merge_list(left: list | None, right: list | None) -> list:
    return (left or []) + (right or [])


class ReliabilityState(TypedDict, total=False):
    report_date: str
    holdings: dict[str, float]  # code -> 数量

    prices: dict[str, float]
    price_attempts: int
    retry_delays: list[float]

    market_value: float
    idem_key: str
    publish_result: dict

    final_status: str
    error: str
    audit: Annotated[list[str], merge_list]


def report_idem_key(thread_id: str, report_date: str) -> str:
    return f"report:{thread_id}:{report_date}"


def build_reliability_graph(
    store: ReliabilityStore,
    api: FakeReportApi,
    *,
    price_provider: Callable[[int], dict[str, float]],
    max_attempts: int = 3,
    base_delay: float = 0.5,
    sleep: Callable[[float], None] | None = None,
    crash_first_publish: bool = False,
    checkpointer=None,
):
    """编译可靠性图。

    price_provider(attempt) 返回 {code: price}，可抛 Retryable/NonRetryable。
    crash_first_publish=True 时，外部 API 首次提交后模拟响应丢失（节点报错）。
    """

    def fetch_prices(state: ReliabilityState) -> dict:
        try:
            prices, meta = retry_call(
                price_provider,
                attempts=max_attempts,
                base_delay=base_delay,
                sleep=sleep,
            )
            return {
                "prices": prices,
                "price_attempts": meta["attempts"],
                "retry_delays": meta["delays"],
                "audit": [f"fetch:ok@{meta['attempts']}"],
            }
        except NonRetryableError as exc:
            return {
                "final_status": "failed",
                "error": f"不可重试错误：{exc}",
                "audit": ["fetch:non-retryable"],
            }
        except RetryExhausted as exc:
            return {
                "final_status": "failed",
                "error": str(exc),
                "price_attempts": exc.attempts,
                "retry_delays": exc.delays,
                "audit": ["fetch:exhausted"],
            }

    def route_after_fetch(state: ReliabilityState) -> str:
        return "compute" if state.get("prices") else END

    def compute(state: ReliabilityState) -> dict:
        prices = state.get("prices", {})
        holdings = state.get("holdings", {})

        missing = [code for code in holdings if code not in prices]
        if missing:
            return {
                "final_status": "failed",
                "error": f"缺少行情：{missing}",
                "audit": ["compute:missing-price"],
            }

        market_value = round(
            sum(qty * float(prices[code]) for code, qty in holdings.items()), 2
        )
        return {"market_value": market_value, "audit": ["compute"]}

    def route_after_compute(state: ReliabilityState) -> str:
        return "publish" if state.get("final_status") != "failed" else END

    def publish(state: ReliabilityState, config) -> dict:
        thread_id = config["configurable"]["thread_id"]
        report_date = state.get("report_date", "")
        idem_key = report_idem_key(thread_id, report_date)

        # 第一道：本地台账已完成（例如检查点其实已写、节点被再次调度）。
        local = store.get_published_report(idem_key)
        if local is not None and local.get("status") == "done":
            return {
                "idem_key": idem_key,
                "publish_result": local["result"],
                "final_status": "published",
                "audit": ["publish:local-ledger-hit"],
            }

        payload = {
            "report_date": report_date,
            "market_value": state.get("market_value"),
            "holdings": state.get("holdings", {}),
            "prices": state.get("prices", {}),
        }

        # 第二道：外部 API 幂等。即使这里因“响应丢失”抛错，重放也不会重复发送。
        api_result = api.publish(
            idem_key,
            payload,
            crash_after_first_commit=crash_first_publish,
        )

        result = {**payload, **api_result}
        store.mark_report_published(idem_key, thread_id, report_date, result)

        audit = (
            "publish:external-replay"
            if api_result.get("duplicate")
            else "publish:external-sent"
        )
        return {
            "idem_key": idem_key,
            "publish_result": result,
            "final_status": "published",
            "audit": [audit],
        }

    graph = StateGraph(ReliabilityState)
    graph.add_node("fetch_prices", fetch_prices)
    graph.add_node("compute", compute)
    graph.add_node("publish", publish)

    graph.add_edge(START, "fetch_prices")
    graph.add_conditional_edges(
        "fetch_prices", route_after_fetch, {"compute": "compute", END: END}
    )
    graph.add_conditional_edges(
        "compute", route_after_compute, {"publish": "publish", END: END}
    )
    graph.add_edge("publish", END)

    return graph.compile(checkpointer=checkpointer)


def thread_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": str(thread_id)}}


def run_once(
    app,
    store: ReliabilityStore,
    *,
    thread_id: str,
    report_date: str,
    holdings: dict[str, float],
    job_key: str | None = None,
    owner: str | None = None,
    ttl_seconds: float = 300.0,
) -> dict[str, Any]:
    """带并发租约的一次调度入口（模拟 cron / worker 触发）。

    抢不到锁时返回 skipped，不执行图；正常结束或抛错都会释放自己的租约，
    TTL 仅用于持有者进程被强杀、无法主动释放时的兜底。
    """
    lock_key = job_key or f"daily-review:{report_date}"
    token = store.acquire_lease(
        lock_key, owner=owner or new_owner(), ttl_seconds=ttl_seconds
    )
    if token is None:
        current = store.get_lease(lock_key)
        return {
            "skipped": "lock_held",
            "lock_key": lock_key,
            "owner": current["owner"] if current else None,
        }

    try:
        return app.invoke(
            {
                "report_date": report_date,
                "holdings": holdings,
                "audit": [],
            },
            thread_config(thread_id),
        )
    finally:
        store.release_lease(lock_key, token)


def resume_after_crash(app, thread_id: str) -> dict:
    """节点抛错、检查点停在该节点后，用 None 输入从断点续跑。"""
    return app.invoke(None, thread_config(thread_id))
