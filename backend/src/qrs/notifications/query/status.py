"""只读投影通知启用、来源、发送器及当前和历史回执，不解释交易事实。"""

from collections import Counter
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


def pipeline_status(settings, deployment_id=None, overrides=None):
    """损坏的本地通知事实只影响通知状态，不中断账户和概览查询。"""
    import sqlite3

    try:
        return _pipeline_status(settings, deployment_id, overrides)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
        return dict(
            status="degraded",
            enabled=True,
            as_of=None,
            source=None,
            sender=None,
            current_counts={},
            historical_counts={},
            configuration_error="通知状态不可读：" + type(error).__name__,
        )


def _pipeline_status(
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
    enabled = config.enabled and (not deployment_id or subscription.enabled)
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
    marker = root / "activation.json"
    activation = (source or {}).get("activation_at")
    if not deployment_id:
        activation = read_json(marker).get("activation_at") if marker.exists() else None
    checks = {}
    if not deployment_id:
        for key in ("service", "platform", "data"):
            path = root / (key + ".json")
            if path.exists():
                checks[key] = read_json(path)
    sender = read_json(sender_path) if sender_path.is_file() else None
    # 先读完两份心跳，再取核对时刻，避免并发更新被误判为未来时间。
    now = datetime.now(UTC)
    for value in (source, sender, *checks.values()):
        if value:
            at = value.get("updated_at")
            age = (now - datetime.fromisoformat(at)).total_seconds() if at else None
            if age is None or not 0 <= age < 45:
                value["state"] = "stale"
    current, historical = Counter(), Counter()
    queues = []
    channels = {}
    disposition = {}
    problems = {}
    successes = {}
    actionable = 0
    overdue = 0
    path = settings.storage_root / "notifications.db"
    if path.is_file():
        with closing(
            NotificationStore(path, initialize=False).connect(readonly=True)
        ) as db:
            predicate = "e.deployment_id=?" if deployment_id else "1=1"
            params = [deployment_id] if deployment_id else []
            since = activation or "9999"
            query = (
                """WITH facts AS (
                SELECT d.channel_id,d.target_digest, d.state,
                     d.updated_at,d.attempt_count, d.ack_at,
                    COALESCE(json_extract(d.last_error,'$.code'),'') code,
                    COALESCE(r.recorded_at,e.created_at) recorded,
                    CASE WHEN e.deployment_id IS NOT NULL THEN 'deployment'
                        WHEN e.category='market_watch' THEN 'market_watch'
                        WHEN
                          json_extract(e.payload_json,'$.payload.metadata.pipeline_id')
                          IS NOT NULL THEN 'data'
                        WHEN e.category='health_alert' THEN 'service' ELSE 'custom' END
                          origin,
                    json_extract(e.payload_json,'$.alert_tier') tier,
                    CAST((d.state='pending' AND e.expires_at<=?) OR
                        (d.state='sending' AND COALESCE(d.lease_until,'')<=?) AS
                          INTEGER) late
                FROM deliveries d JOIN events e USING(event_id)
                LEFT JOIN routing_decisions r USING(event_id) WHERE """
                + predicate
                + """),
            classified AS (
                SELECT *, (recorded>=? OR (attempt_count>0 AND updated_at>=? AND ack_at
                  IS NULL)
                       OR state IN ('pending','sending')) recent,
                  CASE WHEN state!='failed' THEN state
                    WHEN code='expired' THEN 'expired'
                    WHEN code IN ('incident_ended',
                      'deployment_inactive', 'ordinary_suspended',
                      'observation_stopped') THEN 'lifecycle_cancelled'
                    WHEN code IN ('subscription_disabled',
                      'before_delivery_cutoff','fault_not_received',
                      'deployment_notifications_disabled',
                      'workspace_notifications_disabled', 'route_revoked',
                      'cancelled_invalid_draft') THEN 'cancelled'
                    ELSE 'failed' END outcome
                FROM facts)
            SELECT origin,channel_id,target_digest,tier,recent,
                outcome,count(*) n,sum(late) late,
                min(recorded) oldest,max(updated_at) latest,
                max(CASE WHEN attempt_count>0 AND ack_at IS NULL THEN updated_at END)
                  attempted
            FROM classified GROUP BY origin,channel_id,
                target_digest,tier,recent,outcome"""
            )
            for row in db.execute(
                query, [now.isoformat(), now.isoformat(), *params, since, since]
            ):
                outcome = row["outcome"]
                (current if row["recent"] else historical)[outcome] += row["n"]
                overdue += row["late"] or 0
                if row["recent"] and row["attempted"]:
                    key = (
                        row["channel_id"],
                        row["target_digest"],
                        row["tier"] or "unknown",
                    )
                    if outcome in {"failed", "unknown"}:
                        problems[key] = max(problems.get(key, ""), row["latest"])
                    elif outcome == "sent" and row["target_digest"]:
                        successes[key] = max(successes.get(key, ""), row["attempted"])
                if outcome in {"pending", "sending"}:
                    queues.append(
                        dict(
                            source=row["origin"],
                            channel=row["channel_id"],
                            tier=row["tier"],
                            state=outcome,
                            count=row["n"],
                            oldest_at=row["oldest"],
                            wait_seconds=max(
                                0,
                                (
                                    now - datetime.fromisoformat(row["oldest"])
                                ).total_seconds(),
                            ),
                            overdue=row["late"] or 0,
                        )
                    )
                if row["channel_id"].startswith("archive:"):
                    continue
                info = channels.setdefault(row["channel_id"], {})
                if row["attempted"]:
                    info["last_attempt"] = max(
                        info.get("last_attempt", ""), row["attempted"]
                    )
                    if outcome == "sent":
                        info["last_accepted"] = max(
                            info.get("last_accepted", ""), row["attempted"]
                        )
                if outcome in {"failed", "unknown", "expired"}:
                    info["last_" + outcome] = max(
                        info.get("last_" + outcome, ""), row["latest"]
                    )
            disposition = dict(
                db.execute(
                    "SELECT r.reason,COUNT(*) FROM routing_decisions r "
                    "JOIN events e USING(event_id) WHERE "
                    + predicate
                    + " AND r.recorded_at>=? GROUP BY r.reason",
                    [*params, since],
                )
            )
            for key, last in problems.items():
                if successes.get(key, "") <= last:
                    actionable += 1
                    channels[key[0]].setdefault("unverified_tiers", {})[key[2]] = last
            for key, accepted in successes.items():
                channels[key[0]].setdefault("accepted_tiers", {})[key[2]] = accepted
    if sender:
        for name in sender.get("channels", {}):
            if not deployment_id or name in channels:
                channels.setdefault(name, {}).update(sender["channels"][name])
        for info in channels.values():
            info["verified"] = bool(
                info.get("last_accepted")
                and (
                    not config.delivery_since
                    or datetime.fromisoformat(info["last_accepted"])
                    >= config.delivery_since
                )
            )
        if deployment_id and sender.get("configuration_errors"):
            errors = {
                key: v
                for key, v in sender["configuration_errors"].items()
                if key in channels
            }
            sender["configuration_errors"] = errors
            if not errors and sender["state"] == "degraded":
                sender["state"] = "healthy"
    sender = _sender_health(sender, overdue)
    good = (
        source
        and source.get("state") == "healthy"
        and not source.get("late_reports")
        and all(check["state"] in {"healthy", "inactive"} for check in checks.values())
        and sender
        and sender.get("state") == "healthy"
        and (source.get("extension") or {}).get("state") != "failed"
    )
    status = (
        "inactive"
        if not enabled
        else "unknown"
        if good and not activation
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
                    "next_reports",
                    "late_reports",
                )
            },
            "checks": checks,
            "activation_at": activation,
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
        sender.update(channels=channels, queues=queues)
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
