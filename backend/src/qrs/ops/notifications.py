"""平台服务使用持久事故状态投递，部署服务由部署巡检单一归口。

本模块由管家注入清单与运行目录；同一事故经过确认及恢复稳定窗口后产生事件。
"""

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qrs.config import Settings, get_settings
from qrs.io import read_json
from qrs.notifications import NotificationEvent, emit_notification
from qrs.notifications.contracts import NotificationPayload
from qrs.notifications.incidents import advance_incident
from qrs.notifications.settings import load_settings
from qrs.ops.contracts import ServiceRuntimeRow, ServiceSpec
from qrs.storage.atomic import atomic_json


def emit_service_edge(
    row: ServiceRuntimeRow,
    settings: Settings | None = None,
    *,
    specs: dict[str, ServiceSpec],
    runtime: Path,
    at: datetime | None = None,
) -> None:
    """每轮观察共享服务；瞬断、受控停止和正常退出不产生故障与恢复卡。"""
    spec = specs[row.service_id]
    if spec.deployment_id:
        return
    settings = settings or get_settings()
    at = at or datetime.now(UTC)
    path = runtime / "notification-incidents" / f"{row.service_id}.json"
    previous = read_json(path) if path.exists() else {}
    if row.desired_state == "stopped":
        atomic_json(
            path,
            {
                "state": "healthy",
                "incident_seq": previous.get("incident_seq", 0),
                "pending": [],
            },
        )
        return
    for pending in previous.get("pending", []):
        emit_notification(NotificationEvent.model_validate(pending), settings=settings)
    failing = row.actual_state in {"backing_off", "circuit_open", "crashed_locked"}
    if row.actual_state == "starting" and previous.get("state") in {
        "suspecting",
        "open",
        "flapping",
    }:
        failing = True
    value, edge = advance_incident(
        previous, failing, at, immediate=row.actual_state == "circuit_open"
    )
    if failing:
        value["root_cause"] = row.last_error_summary or "服务意外停止"
    if edge:
        key = f"ops:{row.service_id}:{value['incident_seq']}:{edge}"
        event = NotificationEvent(
            event_id="ops:" + hashlib.sha256(key.encode()).hexdigest()[:32],
            environment="platform",
            category="health_alert",
            severity="info" if edge == "recovered" else "error",
            title=(spec.display_name or "平台服务")
            + ("已恢复" if edge == "recovered" else "运行故障"),
            dedupe_key=key,
            created_at=at,
            expires_at=at + timedelta(hours=6),
            details_url=load_settings(settings.config_root / "notifications").link("/"),
            payload=NotificationPayload(
                summary="服务已恢复" if edge == "recovered" else value["root_cause"],
                metadata={
                    "subtype": "recovery" if edge == "recovered" else edge,
                    "display_timezone": load_settings(
                        settings.config_root / "notifications"
                    ).display_timezone,
                    "display_name": spec.display_name or "平台服务",
                    "service_id": row.service_id,
                    "tier": row.tier,
                    "actual_state": row.actual_state,
                    "automatic_retry": row.actual_state == "backing_off",
                    "started_at": value["started_at"],
                    "incident_id": key,
                    "duration_seconds": (
                        at - datetime.fromisoformat(value["started_at"])
                    ).total_seconds(),
                    "failure_count": value.get("failure_count", 1),
                    "root_cause": value.get("root_cause"),
                },
            ),
        )
        value["pending"] = [event.model_dump(mode="json")]
    atomic_json(path, value)
    if value["pending"]:
        for pending in value["pending"]:
            emit_notification(
                NotificationEvent.model_validate(pending), settings=settings
            )
        value["pending"] = []
        atomic_json(path, value)
