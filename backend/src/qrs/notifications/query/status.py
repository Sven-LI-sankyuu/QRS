"""只读投影通知启用、来源、发送器及当前和历史回执，不解释交易事实。"""

from contextlib import closing
from datetime import UTC, datetime

from qrs.io import read_json
from qrs.notifications.settings import load_settings
from qrs.notifications.store import NotificationStore


def _sender_health(sender, overdue):
    """心跳须属于本次实际进程，过期待投或已过租约均为积压，不在查询侧处置。"""
    from qrs.ops.query import process_identity

    if not sender:
        return None
    if sender["state"] == "healthy":
        pid = sender.get("pid")
        identity = process_identity(pid) if type(pid) is int else None
        if not identity or identity != sender.get("process_instance"):
            sender.update(state="unverified", message="发送进程已退出或启动身份不符")
        elif overdue:
            sender.update(
                state="degraded", message="存在已过期的待发消息或超时的发送租约"
            )
    sender["overdue_count"] = overdue
    return sender


def pipeline_status(
    settings, deployment_id: str | None = None, overrides: dict | None = None
) -> dict:
    """缺少首次心跳明确失败；历史未知单独保留，不冒充当前来源故障。"""
    try:
        config = load_settings(settings.config_root / "notifications")
        subscription = config.subscription(overrides, deployment_id=deployment_id)
    except Exception as exc:
        return dict(
            status="degraded",
            enabled=True,
            as_of=None,
            source=None,
            sender=None,
            current_counts={},
            historical_counts={},
            configuration_error="通知配置无效：" + type(exc).__name__,
        )
    enabled = config.enabled and subscription.enabled
    root = settings.storage_root / "health_probes"
    source_path = root / (
        f"producer-{deployment_id}.json" if deployment_id else "producers.json"
    )
    sender_path = settings.runtime_root / "services/notification-worker.json"
    source = read_json(source_path) if source_path.is_file() else None
    if source is None and deployment_id:
        global_path = root / "producers.json"
        global_state = read_json(global_path) if global_path.is_file() else {}
        failure = next(
            (
                row
                for row in global_state.get("errors", [])
                if row["deployment_id"] == deployment_id
            ),
            None,
        )
        if failure:
            source = dict(
                state="failed",
                updated_at=global_state["updated_at"],
                error_type=failure["error_type"],
                last_error=failure["message"],
            )
    sender = read_json(sender_path) if sender_path.is_file() else None
    # 先读完两份心跳，再取核对时刻，避免并发更新被误判为未来时间。
    now = datetime.now(UTC)
    for value in (source, sender):
        if value:
            at = value.get("updated_at")
            age = (now - datetime.fromisoformat(at)).total_seconds() if at else None
            if age is None or not 0 <= age < 45:
                value["state"] = "stale"
    current, historical = {}, {}
    disposition = {}
    actionable = 0
    overdue = 0
    path = settings.storage_root / "notifications.db"
    if path.is_file():
        with closing(
            NotificationStore(path, initialize=False).connect(readonly=True)
        ) as db:
            predicate = "e.deployment_id=?" if deployment_id else "1=1"
            params = [deployment_id] if deployment_id else []
            activation = (source or {}).get("activation_at") or now.isoformat()
            has_decisions = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='routing_decisions'"
                ).fetchone()
            )
            joined = (
                " LEFT JOIN routing_decisions r USING(event_id)"
                if has_decisions
                else ""
            )
            at = (
                "COALESCE(r.recorded_at,e.created_at)"
                if has_decisions
                else "e.created_at"
            )
            sql = (
                "SELECT d.state,("
                + at
                + ">=? OR d.state IN ('pending','sending')) AS recent,COUNT(*) "
                "FROM deliveries d JOIN events e USING(event_id)"
                + joined
                + " WHERE "
                + predicate
                + " GROUP BY d.state,recent"
            )
            for delivery_state, recent, count in db.execute(sql, [activation, *params]):
                target = current if recent else historical
                target[delivery_state] = count
            overdue = db.execute(
                "SELECT COUNT(*) FROM deliveries d JOIN events e USING(event_id) WHERE "
                + predicate
                + " AND ((d.state='pending' AND julianday(e.expires_at)<=julianday(?)) "
                "OR (d.state='sending' AND (d.lease_until IS NULL OR "
                "julianday(d.lease_until)<=julianday(?))))",
                [*params, now.isoformat(), now.isoformat()],
            ).fetchone()[0]
            if has_decisions:
                disposition = dict(
                    db.execute(
                        "SELECT r.reason,COUNT(*) FROM routing_decisions r "
                        "JOIN events e USING(event_id) WHERE "
                        + predicate
                        + " AND r.recorded_at>=? GROUP BY r.reason",
                        [*params, activation],
                    ).fetchall()
                )
            actionable = db.execute(
                "SELECT COUNT(*) FROM deliveries d JOIN events e USING(event_id)"
                + joined
                + " WHERE "
                + predicate
                + " AND "
                + at
                + ">=? AND (d.state='unknown' OR "
                "(d.state='failed' AND "
                "COALESCE(json_extract(d.last_error,'$.code'),'') "
                "NOT IN ('expired','deployment_inactive','ordinary_suspended',"
                "'deployment_notifications_disabled',"
                "'workspace_notifications_disabled','subscription_disabled')))",
                [*params, activation],
            ).fetchone()[0]
    sender = _sender_health(sender, overdue)
    good = (
        source
        and source.get("state") == "healthy"
        and sender
        and sender.get("state") == "healthy"
        and (source.get("extension") or {}).get("state") != "failed"
    )
    status = (
        "inactive"
        if not enabled
        else "healthy"
        if good and not actionable and not disposition.get("unmatched")
        else "degraded"
    )
    if source:
        source = {
            **{
                key: source.get(key)
                for key in (
                    "state",
                    "updated_at",
                    "activation_at",
                    "cursor",
                    "last_error",
                    "error_type",
                    "extension",
                )
            },
            "pending_count": len(source.get("pending", [])),
            "statement_count": len(source.get("statements", [])),
            "periods": source.get("periods", {}),
        }
    if sender:
        sender = {
            key: sender.get(key)
            for key in (
                "state",
                "updated_at",
                "error_type",
                "message",
                "tick_seconds",
                "overdue_count",
                "configuration_errors",
            )
        }
    return dict(
        status=status,
        enabled=enabled,
        as_of=(source or {}).get("updated_at"),
        source=source,
        sender=sender,
        current_counts=current,
        historical_counts=historical,
        disposition_counts=disposition,
        configuration_error=(
            "渠道配置无效：" + ",".join(sorted(sender.get("configuration_errors", {})))
        )
        if sender and sender.get("configuration_errors")
        else None,
    )
