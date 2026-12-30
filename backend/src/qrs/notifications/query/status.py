"""只读投影通知启用、来源、发送器及当前和历史回执，不解释交易事实。"""

from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from qrs.config import Settings
from qrs.io import read_json
from qrs.notifications.settings import load_settings
from qrs.notifications.store import NotificationStore


def check_heartbeat(value: dict[str, Any] | None, now: datetime) -> None:
    """只在查询副本上标记过期，缺少时间或来自未来的心跳也不能证明健康。"""
    if value:
        at = value.get("updated_at")
        age = (now - datetime.fromisoformat(at)).total_seconds() if at else None
        if age is None or not 0 <= age < 45:
            value["state"] = "stale"


def _sender_health(
    sender: dict[str, Any] | None, overdue: int
) -> dict[str, Any] | None:
    """心跳须属于本次实际进程，过期待投或已过租约均为积压，不在查询侧处置。"""
    from qrs.ops.query import process_identity

    if not sender:
        return None
    if sender["state"] in {"healthy", "degraded"}:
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


def _evidence(path, *, marker=False):
    """独立校验一份心跳，缺失、格式错误和过期分别保留。"""
    try:
        value = read_json(path)
        if not isinstance(value, dict):
            raise TypeError
        if not marker and not isinstance(value.get("state"), str):
            raise ValueError
        for field in ("activation_at", "last_success_at", "started_at", "updated_at"):
            stamp = value.get(field)
            if stamp is not None and not datetime.fromisoformat(stamp).tzinfo:
                raise ValueError
        for field in ("channels", "configuration_errors", "extension"):
            if value.get(field) is not None and not isinstance(value[field], dict):
                raise TypeError
        if not all(isinstance(v, dict) for v in (value.get("channels") or {}).values()):
            raise TypeError
        if "pipelines" in value and (
            not isinstance(value["pipelines"], dict)
            or not all(isinstance(v, dict) for v in value["pipelines"].values())
        ):
            raise TypeError
        for field in ("pending", "statements", "errors"):
            if field in value and not isinstance(value[field], list):
                raise TypeError
        return value
    except FileNotFoundError:
        return dict(state="missing")
    except (OSError, ValueError, TypeError) as error:
        return dict(state="unreadable", error_type=type(error).__name__)


def _outbox(settings, deployment_id, activation, now):
    """只读汇总队列及原始目标回执，不依赖发送进程。"""
    current: Counter[str] = Counter()
    historical: Counter[str] = Counter()
    queues = []
    channels: dict[str, dict[str, Any]] = {}
    disposition = {}
    problems: dict[tuple[str, str | None, str], str] = {}
    successes: dict[tuple[str, str | None, str], str] = {}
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
                for stamp in (row["oldest"], row["latest"], row["attempted"]):
                    if stamp is not None and not datetime.fromisoformat(stamp).tzinfo:
                        raise ValueError("回执时间无时区")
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
    return (
        current,
        historical,
        queues,
        channels,
        disposition,
        problems,
        successes,
        overdue,
    )


def pipeline_status(
    settings: Settings,
    deployment_id: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """每条来源、配置、进程与收件证据独立读取，查询不推进检查或投递。"""
    import sqlite3

    from qrs.notifications import channel_digests, channel_environment
    from qrs.notifications.router import load_routes

    directory = settings.config_root / "notifications"
    config = None
    enabled = True
    errors = []
    targets = {}
    tiers = {}
    try:
        config = load_settings(directory)
        subscription = config.subscription(overrides, deployment_id=deployment_id)
        enabled = config.enabled and (not deployment_id or subscription.enabled)
        if enabled and (directory / "settings.yaml").exists():
            destinations, routes = load_routes(directory)
            targets = channel_digests(destinations, channel_environment(settings))
            for rule in routes:
                for key in rule.channel_ids:
                    levels = rule.alert_tier or ["L0", "L1", "L2"]
                    tiers.setdefault(key, set()).update(
                        [levels] if isinstance(levels, str) else levels
                    )
            if set(tiers) - targets.keys():
                errors.append("渠道地址缺失")
    except Exception as exc:
        errors.append("通知配置无效：" + type(exc).__name__)
    root = settings.storage_root / "health_probes"
    source = _evidence(
        root / (f"producer-{deployment_id}.json" if deployment_id else "producers.json")
    )
    checks = {}
    activation = source.get("activation_at")
    if deployment_id and source["state"] == "missing":
        global_state = _evidence(root / "producers.json")
        for row in global_state.get("errors", []):
            if isinstance(row, dict) and row.get("deployment_id") == deployment_id:
                source = dict(
                    state="failed",
                    updated_at=global_state.get("updated_at"),
                    error_type=row.get("error_type"),
                    last_error=row.get("message"),
                )
                break
    if not deployment_id:
        marker = _evidence(root / "activation.json", marker=True)
        activation = marker.get("activation_at")
        if marker.get("error_type"):
            errors.append("通知启用边界不可读：" + marker["error_type"])
        for name in ("service", "platform", "data"):
            check = _evidence(root / (name + ".json"))
            if config and (
                (name == "platform" and not getattr(config, "service_alerts", True))
                or (
                    name == "data"
                    and not (
                        getattr(config, "data_alerts", True)
                        or getattr(config, "market_watch", True)
                    )
                )
            ):
                check["state"] = "inactive"
                check["disabled"] = True
            checks[name] = check
    sender = _evidence(settings.runtime_root / "services/notification-worker.json")
    now = datetime.now(UTC)
    for value in (source, sender, *checks.values()):
        if (
            not value.get("disabled")
            and value["state"] not in {"missing", "unreadable"}
            and (value.get("updated_at") or value["state"] != "inactive")
        ):
            check_heartbeat(value, now)
    outbox_error = None
    try:
        (
            current,
            historical,
            queues,
            channels,
            disposition,
            problems,
            successes,
            overdue,
        ) = _outbox(settings, deployment_id, activation, now)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
        outbox_error = type(error).__name__
        (
            current,
            historical,
            queues,
            channels,
            disposition,
            problems,
            successes,
            overdue,
        ) = {}, {}, [], {}, {}, {}, {}, 0
    actionable = 0
    for key, last in problems.items():
        name, target, tier = key
        if successes.get(key, "") <= last and name in channels:
            actionable += 1
            levels = channels[name].setdefault("unverified_tiers", {})
            levels[tier] = max(last, levels.get(tier, ""))
    for name, progress in (sender.get("channels") or {}).items():
        if not deployment_id or name in channels:
            channels.setdefault(name, {}).update(
                {
                    k: progress[k]
                    for k in ("busy_seconds", "last_result_at", "result")
                    if k in progress
                }
            )
    if not deployment_id:
        for name in tiers:
            channels.setdefault(name, {})
    since = getattr(config, "delivery_since", None)
    started = sender.get("started_at")
    for name, info in channels.items():
        accepted = {}
        for level in sorted(tiers.get(name, ())):
            stamp = successes.get((name, targets.get(name), level))
            if (
                stamp
                and started
                and datetime.fromisoformat(stamp) <= now
                and datetime.fromisoformat(stamp) >= datetime.fromisoformat(started)
                and (not since or datetime.fromisoformat(stamp) >= since)
            ):
                accepted[level] = stamp
        info.update(
            accepted_tiers=accepted,
            unverified_levels=sorted(tiers.get(name, set()) - accepted.keys()),
            verified=bool(accepted)
            and not info.get("unverified_tiers")
            and not (tiers.get(name, set()) - accepted.keys()),
        )
    if deployment_id and sender.get("configuration_errors"):
        sender["configuration_errors"] = {
            k: v for k, v in sender["configuration_errors"].items() if k in channels
        }
        if not sender["configuration_errors"] and sender["state"] == "degraded":
            sender["state"] = "healthy"
    if sender.get("configuration_errors"):
        errors.append(
            "渠道配置无效：" + ",".join(sorted(sender["configuration_errors"]))
        )
    sender = _sender_health(sender, overdue)
    good = (
        not errors
        and not outbox_error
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
                    "last_success_at",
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
                "started_at",
                "tick_seconds",
                "overdue_count",
                "configuration_errors",
            )
        }
        sender.update(channels=channels, queues=queues, outbox_error=outbox_error)
    return dict(
        status=status,
        enabled=enabled,
        as_of=(source or {}).get("updated_at"),
        source=source,
        sender=sender,
        current_counts=current,
        historical_counts=historical,
        disposition_counts=disposition,
        configuration_error="，".join(errors) or None,
    )
