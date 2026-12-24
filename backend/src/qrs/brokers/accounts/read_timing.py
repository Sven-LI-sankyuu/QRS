"""按当前部署事件采集账户读取耗时。回调只推动输入取证，不共享账户缓存或发送权限。"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from time import perf_counter_ns

_active = ContextVar("account_read", default=None)


@contextmanager
def read_scope(timings, progress=None):
    """每一轮独立收集，嵌套的库调用仍使用原时钟与会话。"""
    token = _active.set((timings, progress))
    try:
        yield
    finally:
        _active.reset(token)


@contextmanager
def measure_read(name):
    """记录每个用途的调用次数、累计和最长耗时，嵌套耗时不得相加。"""
    active = _active.get()
    if active is None:
        yield
        return
    start = perf_counter_ns()
    started_at = datetime.now(UTC)
    try:
        yield
    finally:
        elapsed = perf_counter_ns() - start
        item = active[0].setdefault(name, dict(count=0, total_ns=0, max_ns=0))
        if name in {
            "strategy_callback",
            "native_write",
            "native_ack",
            "independent_observation",
            "account_snapshot",
        }:
            item.setdefault("intervals", []).append(
                dict(
                    started_at=started_at.isoformat(),
                    returned_at=datetime.now(UTC).isoformat(),
                )
            )
        item["count"] += 1
        item["total_ns"] += elapsed
        item["max_ns"] = max(item["max_ns"], elapsed)


def read_progress():
    """仅部署主线程可在等待期间推进只读输入。"""
    active = _active.get()
    return active[1] if active else None
