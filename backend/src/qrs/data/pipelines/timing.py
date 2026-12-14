"""给现有采集运行累计阶段耗时。并发任务共享同一计数器，累计时间与墙钟耗时分别记录。"""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from threading import Lock
from time import monotonic

_current = ContextVar("pipeline_timing", default=None)


@contextmanager
def measure_run():
    """仅在受管任务内计量，退出时形成可写入运行记录的摘要。"""
    started = monotonic()
    totals = Counter()
    counts = Counter()
    token = _current.set((Lock(), totals, counts))
    report = {"worker_started_at": datetime.now(UTC).isoformat()}
    try:
        yield report
    finally:
        _current.reset(token)
        report.update(
            elapsed_ms=round((monotonic() - started) * 1000, 3),
            stage_ms={k: round(v * 1000, 3) for k, v in totals.items()},
            counts=dict(counts),
        )


@contextmanager
def stage(name):
    """等待、失败和重试均计入各自阶段，线程累计时间不能相加当作实际耗时。"""
    metrics = _current.get()
    if metrics is None:
        yield
        return
    lock, totals, counts = metrics
    start = monotonic()
    try:
        yield
    finally:
        elapsed = monotonic() - start
        with lock:
            totals[name] += elapsed
            counts[name] += 1


def record_chunks(planned, completed, reused):
    """每批在内存记录进度，工作进程退出时统一提交。"""
    metrics = _current.get()
    if metrics is not None:
        lock, _, counts = metrics
        with lock:
            counts.update(
                {
                    "chunks_planned": planned,
                    "chunks_completed": completed,
                    "chunks_reused": reused,
                }
            )
