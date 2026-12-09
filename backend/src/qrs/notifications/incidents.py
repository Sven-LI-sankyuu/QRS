"""供部署与平台生产者复用纯降噪状态机，不读取健康来源或发送通知。

调用者保存返回投影及待发事件；确认、恢复和震荡窗口由同一组时间规则定义。
"""

from datetime import datetime
from typing import Any

CONFIRMATION_SECONDS = 60
RECOVERY_SECONDS = 120
FLAPPING_SECONDS = 1800


def advance_incident(
    previous: dict[str, Any],
    failing: bool,
    now: datetime,
    *,
    immediate: bool = False,
    confirmation_seconds: int = CONFIRMATION_SECONDS,
) -> tuple[dict[str, Any], str | None]:
    """推进一次事故，返回完整状态与至多一个 open、flapping 或 recovered 边沿。"""
    if confirmation_seconds < 0:
        raise ValueError("故障确认期不能为负数")
    value = dict(previous)
    state = value.get("state", "healthy")
    if state == "degraded":
        state = "open" if value.get("notification_issues") else "suspecting"
        value.setdefault("incident_seq", value.get("transition", 0))
        value.setdefault("failure_count", 1)
    if state == "inactive":
        state = "healthy"
    value.update(state=state, updated_at=now.isoformat(), pending=[])
    recent = [
        at
        for at in value.get("recent_failures", [])
        if 0 <= (now - datetime.fromisoformat(at)).total_seconds() <= FLAPPING_SECONDS
    ]
    value["recent_failures"] = recent
    if failing:
        if state == "healthy":
            value.update(
                state="suspecting",
                started_at=now.isoformat(),
                failure_started_at=now.isoformat(),
                failure_count=1,
                fault_duration_seconds=0,
                flapping=False,
            )
            state = "suspecting"
        elif state == "recovering":
            value["failure_count"] = value.get("failure_count", 1) + 1
            value["failure_started_at"] = now.isoformat()
            value["recovered_at"] = None
            value["recent_failures"] = [*recent, now.isoformat()]
            value["state"] = "flapping"
            if not value.get("flapping"):
                value["flapping"] = True
                return value, "flapping"
        if state == "suspecting":
            age = (now - datetime.fromisoformat(value["started_at"])).total_seconds()
            if age >= confirmation_seconds or immediate:
                value["incident_seq"] = value.get("incident_seq", 0) + 1
                value["recent_failures"] = [*recent, value["started_at"]]
                flapping = len(value["recent_failures"]) >= 2
                value["failure_count"] = len(value["recent_failures"])
                value.update(
                    state="flapping" if flapping else "open", flapping=flapping
                )
                return value, value["state"]
    elif state == "suspecting":
        value.update(state="healthy", started_at=None, failure_started_at=None)
    elif state in {"open", "flapping"}:
        start = value.get("failure_started_at") or value["started_at"]
        elapsed = (now - datetime.fromisoformat(start)).total_seconds()
        value.update(
            state="recovering",
            recovered_at=now.isoformat(),
            failure_started_at=None,
            fault_duration_seconds=value.get("fault_duration_seconds", 0) + elapsed,
        )
    elif state == "recovering":
        elapsed = (now - datetime.fromisoformat(value["recovered_at"])).total_seconds()
        if elapsed >= RECOVERY_SECONDS:
            value.update(
                state="healthy",
                duration_seconds=(
                    now - datetime.fromisoformat(value["started_at"])
                ).total_seconds(),
            )
            return value, "recovered"
    return value, None
