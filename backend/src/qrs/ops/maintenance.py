"""在单一维护进程内调度数据、官方报表、部署通知生产和健康巡检。

各子任务保留原有独占锁和权威账本；通知故障独立记录。
下载仍由数据调度器通过专用直连子进程执行。
"""

import argparse
import logging
import signal
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from threading import Event

from qrs.config import get_settings
from qrs.data.pipelines.scheduler import maintain_all
from qrs.deployment.observation.broker_schedule import BrokerSchedule
from qrs.deployment.observation.review_schedule import ReviewSchedule
from qrs.deployment.observation.statement_schedule import StatementSchedule
from qrs.ops.notification_maintenance import tick_notifications
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def serve(*, preparation=None, observations_only=False, external_publishers=()) -> None:
    """串联有界维护轮次，保留原有通知和数据心跳供查询独立核验。"""
    settings = get_settings()
    statements = StatementSchedule(settings)
    reviews = ReviewSchedule(settings)
    accounts = BrokerSchedule(settings, external_publishers=external_publishers)
    next_probe = 0.0

    def tick() -> bool:
        """先生产通知与巡检，再安排官方报表；报表下载由原调度管理。"""
        nonlocal next_probe
        if not observations_only and time.monotonic() >= next_probe:
            tick_notifications(settings)
            next_probe = time.monotonic() + 10
        active = statements.tick()
        for name, task in (("accounts", accounts), ("reviews", reviews)):
            try:
                active = task.tick() or active
            except Exception as exc:
                logging.getLogger(__name__).exception("观察任务失败 %s", name)
                atomic_json(
                    settings.storage_root
                    / "deployment_views"
                    / (name + "-failure.json"),
                    dict(error=type(exc).__name__, at=datetime.now(UTC).isoformat()),
                )
        if preparation is not None:
            return preparation.tick() or active
        return active

    with ExitStack() as stack:
        if observations_only:
            if preparation is not None:
                raise ValueError("独立观察模式不能接管时段准备")
            stack.enter_context(
                exclusive_lock(settings.storage_root / "data_ops/scheduler.lock")
            )
            stop = Event()

            def finish(*_):
                """在当前轮后释放维护锁与子任务。"""
                stop.set()

            for sig in (signal.SIGTERM, signal.SIGINT):
                stack.callback(signal.signal, sig, signal.signal(sig, finish))
        else:
            stack.enter_context(
                exclusive_lock(settings.storage_root / "health_probes/service.lock")
            )
        try:
            if observations_only:
                while not stop.is_set():
                    tick()
                    stop.wait(1)
            else:
                maintain_all(settings, maintenance_tick=tick, poll_seconds=1)
        finally:
            statements.close()
            reviews.close()
            accounts.close()
            if preparation is not None:
                preparation.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--observations-only",
        action="store_true",
        help="数据、准备和巡检已独立运行，仅调度报表、账户与复盘",
    )
    parser.add_argument(
        "--external-publisher",
        action="append",
        default=[],
        help="仍由原发布者写账户视图的部署，可重复指定",
    )
    options = parser.parse_args()
    serve(
        observations_only=options.observations_only,
        external_publishers=options.external_publisher,
    )
