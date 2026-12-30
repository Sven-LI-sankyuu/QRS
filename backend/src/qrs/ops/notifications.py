"""平台服务使用持久事故状态投递，部署服务由部署巡检单一归口。

独立巡检读取管家已提交的变化和当前进程证据；同一事故经过确认及恢复稳定窗口后产生事件。
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qrs.config import Settings, get_settings
from qrs.io import read_json
from qrs.notifications import NotificationEvent, emit_notification
from qrs.notifications.contracts import NotificationPayload
from qrs.notifications.incidents import (
    advance_incident,
    close_incident,
    pending_changes,
)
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
    seq: int | None = None,
) -> None:
    """受控停止不报故障，常驻服务意外退出按持续时间确认。"""
    spec = specs[row.service_id]
    if spec.deployment_id:
        return
    settings = settings or get_settings()
    at = at or datetime.now(UTC)
    path = settings.storage_root / "notification-incidents" / f"{row.service_id}.json"
    previous = read_json(path) if path.exists() else {}
    if seq is not None:
        previous["seq"] = seq
    history = previous.get("history", [])
    if row.desired_state == "stopped":
        if previous.get("state") in {"open", "flapping", "recovering"}:
            history.append(close_incident(previous, at, "service_stopped"))
        atomic_json(
            path,
            dict(
                state="healthy",
                seq=previous.get("seq", 0),
                incident_seq=previous.get("incident_seq", 0),
                history=history,
                pending=[],
                updated_at=at.isoformat(),
            ),
        )
        return
    failing = row.actual_state in {
        "backing_off",
        "circuit_open",
        "crashed_locked",
        "stopped",
    }
    if row.actual_state in {"starting", "unverified"}:
        failing = None
    value, edge = advance_incident(
        previous, failing, at, immediate=row.actual_state == "circuit_open"
    )
    if failing:
        value["root_cause"] = row.last_error_summary or "服务意外停止"
    value["service_state"] = row.actual_state
    if edge == "recovered":
        history.append(close_incident(value, at))
    value["history"] = history
    changes = []
    try:
        config = load_settings(settings.config_root / "notifications")
    except Exception:
        config = None
    enabled = config and config.enabled and config.service_alerts
    if edge and enabled and row.service_id != "notification_sender":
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
            details_url=config.link("/"),
            payload=NotificationPayload(
                summary="服务已恢复" if edge == "recovered" else value["root_cause"],
                metadata={
                    "subtype": "recovery" if edge == "recovered" else edge,
                    "display_timezone": config.display_timezone,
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
        changes = [event.model_dump(mode="json")]
    value["pending"] = pending_changes(
        previous.get("pending", []) if enabled else [], changes, at
    )
    atomic_json(path, value)
    if value["pending"] and seq is None:
        for pending in value["pending"]:
            emit_notification(
                NotificationEvent.model_validate(pending), settings=settings
            )
        value["pending"] = []
        atomic_json(path, value)


def _incident_cursor(settings, runtime, database, name):
    """在已有巡检锁内一次性接续原件，缺少记录时保留缺口，不重放历史。"""
    path = settings.storage_root / "notification-incidents" / (name + ".json")
    legacy = runtime / "notification-incidents" / path.name
    marker = path.with_suffix(".registered")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        maximum = db.execute(
            "SELECT coalesce(max(seq),0) FROM ops_changes WHERE service_id=?", (name,)
        ).fetchone()[0]
        if not path.exists():
            if marker.exists():
                raise FileNotFoundError("持久事故记录缺失")
            if legacy.exists():
                prior = read_json(legacy)
                if "seq" not in prior or not prior.get("state"):
                    raise ValueError("原事故记录不完整")
            else:
                migrated = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='ops_incident_origins'"
                ).fetchone()
                if (
                    not migrated
                    or db.execute(
                        "SELECT 1 FROM ops_incident_origins WHERE service_id=?", (name,)
                    ).fetchone()
                ):
                    raise FileNotFoundError("缺少迁移前事故记录")
                prior = {"seq": 0}
            if not 0 <= prior["seq"] <= maximum:
                raise ValueError("原事故位置不符")
            atomic_json(path, prior)
        cursor = read_json(path)["seq"]
        if not 0 <= cursor <= maximum or (
            cursor
            and not db.execute(
                "SELECT 1 FROM ops_changes WHERE service_id=? AND seq=?", (name, cursor)
            ).fetchone()
        ):
            raise ValueError("事故位置与原服务不符")
    if not marker.exists():
        atomic_json(marker, {"service_id": name})
    return cursor


def check_services(settings):
    """每个服务单独追赶已提交变化，损坏的事故文件只阻断本服务。"""
    from .configuration import load_config
    from .query import service_rows
    from .store import OpsStore

    path = settings.config_root / "ops/services.yaml"
    if not path.exists():
        return []
    services, database, runtime = load_config(path, settings=settings)
    specs = {spec.service_id: spec for spec in services}
    errors = []
    for row in service_rows(OpsStore.read(database), specs):
        name = row["service_id"]
        if specs[name].deployment_id:
            continue
        try:
            cursor = _incident_cursor(settings, runtime, database, name)
            with closing(
                sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
            ) as db:
                changes = db.execute(
                    "SELECT seq,fact FROM ops_changes WHERE service_id=? "
                    "AND seq>? ORDER BY seq LIMIT 128",
                    (name, cursor),
                ).fetchall()
            for seq, raw in changes:
                fact = ServiceRuntimeRow(**json.loads(raw))
                emit_service_edge(
                    fact,
                    settings,
                    specs=specs,
                    runtime=runtime,
                    seq=seq,
                    at=datetime.fromisoformat(fact.updated_at),
                )
            if len(changes) < 128:
                row = {
                    k: v
                    for k, v in row.items()
                    if k in ServiceRuntimeRow.__dataclass_fields__
                }
                emit_service_edge(
                    ServiceRuntimeRow(**row), settings, specs=specs, runtime=runtime
                )
                if (
                    row["actual_state"] == "unverified"
                    and row["desired_state"] == "running"
                ):
                    errors.append(dict(service_id=name, error_type="unverified"))
        except Exception as error:
            errors.append(dict(service_id=name, error_type=type(error).__name__))
    return errors
