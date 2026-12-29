"""F4：重试与指数退避（手写最小实现，便于看清机制）。

错误分两类：
- RetryableError：超时、限流、5xx 等“可能是暂时的”，可以退避重试；
- NonRetryableError：参数错误、未知代码、4xx 等“重试也不会变”，立即抛出。

生产中可换成 tenacity 或 LangGraph 的 RetryPolicy，但判断逻辑相同：
只重试瞬时错误、限制次数、退避要有上限，避免把下游打垮。
"""
from __future__ import annotations

import time
from typing import Callable, TypeVar

T = TypeVar("T")


class RetryableError(RuntimeError):
    """可重试的瞬时错误（超时、限流、临时网络/服务错误）。"""


class NonRetryableError(RuntimeError):
    """重试无意义的永久错误（参数非法、资源不存在、鉴权失败）。"""


class RetryExhausted(RuntimeError):
    """重试次数耗尽，包装最后一次错误和退避序列。"""

    def __init__(self, attempts: int, last_error: BaseException, delays: list[float]):
        self.attempts = attempts
        self.last_error = last_error
        self.delays = delays
        super().__init__(
            f"重试 {attempts} 次后仍失败：{type(last_error).__name__}: {last_error}"
        )


def retry_call(
    fn: Callable[[int], T],
    *,
    attempts: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    retry_on: tuple[type[BaseException], ...] = (RetryableError,),
    sleep: Callable[[float], None] | None = None,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> tuple[T, dict]:
    """调用 ``fn(attempt)``，返回 (结果, 元信息)。

    - ``attempts`` 为总尝试次数（含首次）；
    - 第 n 次失败后的等待为 min(max_delay, base_delay * 2**(n-1))；
    - ``sleep`` 可注入，测试时不真正等待；
    - 命中不可重试错误时直接抛原异常；耗尽时抛 ``RetryExhausted``。
    """
    if attempts < 1:
        raise ValueError("attempts 至少为 1")

    do_sleep = sleep or time.sleep
    delays: list[float] = []
    last_error: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            result = fn(attempt)
            return result, {"attempts": attempt, "delays": delays}
        except Exception as exc:  # noqa: BLE001 - 需要分类后决定去留
            last_error = exc
            retryable = isinstance(exc, retry_on)

            if not retryable:
                raise
            if attempt == attempts:
                raise RetryExhausted(attempts, exc, delays) from exc

            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            delays.append(delay)
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            do_sleep(delay)

    # 理论不可达，仅为类型检查兜底。
    raise RetryExhausted(attempts, last_error or RuntimeError("unknown"), delays)
