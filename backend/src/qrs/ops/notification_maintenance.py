"""独立巡检已提交事实，快速账户风险、周期报告、服务和数据分别推进。"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from qrs.deployment.observation.health_probe import HealthProbe
from qrs.deployment.observation.notification_events import DeploymentEventProducer
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def _check(settings, name):
    """只更新本来源的心跳，失败时保留上次进度和其他来源的处理机会。"""
    root = settings.storage_root / "health_probes"
    path = root / (name + ".json")
    from qrs.io import read_json

    try:
        previous = read_json(path) if path.is_file() else {}
        if not isinstance(previous, dict):
            raise ValueError("巡检记录格式异常")
    except (ValueError, TypeError):
        if name == "data":
            raise
        logging.getLogger(__name__).exception(
            "摘要不可读，从各自原记录重新核实 %s", name
        )
        previous = {}
    try:
        if name == "service":
            result = HealthProbe(settings).tick_all()
        elif name == "producers":
            result = DeploymentEventProducer(settings).tick_all()
        elif name == "data":
            from qrs.data.pipelines.notifications import check_data

            result = check_data(settings)
        else:
            from .notifications import check_services

            errors = check_services(settings)
            result = dict(state="failed" if errors else "healthy", errors=errors)
    except Exception as exc:
        logging.getLogger(__name__).exception("通知巡检失败 %s", name)
        result = dict(state="failed", error_type=type(exc).__name__)
        if name == "data" and path.exists():
            try:
                result = {**read_json(path), **result}
            except (ValueError, TypeError, OSError):
                logging.getLogger(__name__).exception("数据巡检进度不可读，保留原件")
                raise
    completed = datetime.now(UTC).isoformat()
    result["updated_at"] = completed
    result["last_success_at"] = (
        completed
        if result["state"] == "healthy" and not result.get("late_reports")
        else previous.get("last_success_at")
    )
    atomic_json(path, result)
    return result


def tick_notifications(settings):
    """单轮部署检查，先风险后报告。"""
    return {name: _check(settings, name) for name in ("service", "producers")}


def run_sources(settings, stop):
    """独占所有来源，每项最多一个在途轮次，慢报告不占用下次风险检查。"""
    from qrs.deployment.observation.notification_activation import activation_boundary
    from qrs.notifications.settings import load_settings

    directory = settings.config_root / "notifications"
    with (
        exclusive_lock(settings.storage_root / "health_probes/service.lock"),
        ThreadPoolExecutor(max_workers=4, thread_name_prefix="probe") as pool,
    ):
        running = {}
        while not stop.is_set():
            try:
                config = load_settings(directory)
                path = directory / "settings.yaml"
                activation_boundary(
                    settings,
                    datetime.now(UTC),
                    config.enabled,
                    configured_at=datetime.fromtimestamp(path.stat().st_mtime, UTC)
                    if path.exists()
                    else None,
                )
            except Exception:
                logging.getLogger(__name__).exception("通知启用边界不可用")
            for name in ("service", "producers", "platform", "data"):
                if name in running:
                    if not running[name].done():
                        continue
                    try:
                        running[name].result()
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "无法持久化巡检结果 %s", name
                        )
                running[name] = pool.submit(_check, settings, name)
            stop.wait(10)
