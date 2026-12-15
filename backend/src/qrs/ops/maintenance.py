"""在单一维护进程内调度数据、官方报表、部署通知生产和健康巡检。

各子任务保留原有独占锁和权威账本；通知故障独立记录。
下载仍由数据调度器通过专用直连子进程执行。
"""

import time
from contextlib import ExitStack

from qrs.config import get_settings
from qrs.data.pipelines.scheduler import maintain_all
from qrs.deployment.observation.statement_schedule import StatementSchedule
from qrs.ops.notification_maintenance import tick_notifications
from qrs.storage.locking import exclusive_lock


def serve(*, preparation=None) -> None:
    """串联有界维护轮次，保留原有通知和数据心跳供查询独立核验。"""
    settings = get_settings()
    statements = StatementSchedule(settings)
    next_probe = 0.0

    def tick() -> bool:
        """先生产通知与巡检，再安排官方报表；报表下载由原调度管理。"""
        nonlocal next_probe
        if time.monotonic() >= next_probe:
            tick_notifications(settings)
            next_probe = time.monotonic() + 10
        active = statements.tick()
        if preparation is not None:
            return preparation.tick() or active
        return active

    with ExitStack() as stack:
        stack.enter_context(
            exclusive_lock(settings.storage_root / "health_probes/service.lock")
        )
        try:
            maintain_all(settings, maintenance_tick=tick, poll_seconds=1)
        finally:
            statements.close()
            if preparation is not None:
                preparation.close()


if __name__ == "__main__":
    serve()
