"""装配部署通知生产与巡检，通知配置和来源失败独立于数据、报表维护。"""

import logging
from datetime import UTC, datetime

from qrs.deployment.observation.health_probe import HealthProbe
from qrs.deployment.observation.notification_events import DeploymentEventProducer
from qrs.storage.atomic import atomic_json


def tick_notifications(settings) -> dict:
    """各来源独立核验并发布失败心跳，交易及数据维护不承担发送网络请求。"""
    result = {}
    for name, factory, filename in (
        ("producer", DeploymentEventProducer, "producers.json"),
        ("probe", HealthProbe, "service.json"),
    ):
        try:
            result[name] = factory(settings).tick_all()
        except Exception as exc:
            logging.getLogger(__name__).exception("通知维护失败：%s", name)
            result[name] = dict(
                state="failed",
                updated_at=datetime.now(UTC).isoformat(),
                error_type=type(exc).__name__,
                message=str(exc),
            )
            atomic_json(
                settings.storage_root / "health_probes" / filename, result[name]
            )
    return result
