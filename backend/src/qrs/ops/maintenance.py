"""在单一维护进程内调度数据、官方报表、通知投递和部署健康巡检。

各子任务保留原有独占锁和权威账本；任一配置或完整性错误使进程明确失败。
下载仍由数据调度器通过专用直连子进程执行。
"""

import os
import time
from contextlib import ExitStack
from datetime import UTC, datetime

from qrs.config import get_settings
from qrs.data.pipelines.scheduler import maintain_all
from qrs.deployment.observation.health_probe import HealthProbe
from qrs.deployment.observation.statement_schedule import StatementSchedule
from qrs.notifications import build_worker
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def serve() -> None:
    """串联有界维护轮次，保留原有通知和数据心跳供查询独立核验。"""
    settings = get_settings()
    root = settings.runtime_root / "services"
    worker = build_worker(settings)
    probe = HealthProbe(settings)
    statements = StatementSchedule(settings)
    next_probe = 0.0

    def tick() -> bool:
        """先更新发送心跳，再巡检生产者；报表下载由原调度管理。"""
        nonlocal next_probe
        started = time.monotonic()
        results = worker.tick()
        atomic_json(
            root / "notification-worker.json",
            {
                "state": "healthy",
                "updated_at": datetime.now(UTC).isoformat(),
                "pid": os.getpid(),
                "results": results,
                "tick_seconds": round(time.monotonic() - started, 3),
            },
        )
        if time.monotonic() >= next_probe:
            probe.tick_all()
            next_probe = time.monotonic() + 10
        return statements.tick()

    with ExitStack() as stack:
        stack.enter_context(exclusive_lock(root / "notification-worker.lock"))
        stack.enter_context(
            exclusive_lock(settings.storage_root / "health_probes/service.lock")
        )
        try:
            maintain_all(settings, maintenance_tick=tick, poll_seconds=1)
        finally:
            statements.close()
            atomic_json(
                root / "notification-worker.json",
                {
                    "state": "stopped",
                    "updated_at": datetime.now(UTC).isoformat(),
                    "pid": os.getpid(),
                },
            )


if __name__ == "__main__":
    serve()
