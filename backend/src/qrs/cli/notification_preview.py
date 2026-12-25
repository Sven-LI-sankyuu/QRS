"""用登记部署和公开的代表事件预览通知，不创建数据库、领取租约或发送请求。"""

from contextlib import closing
from datetime import UTC, datetime

from qrs.deployment.definition.deployment_registry import Deployments
from qrs.notifications import channel_digests, channel_environment
from qrs.notifications.adapters.feishu import validate_webhook
from qrs.notifications.adapters.webhook import WebhookAdapter
from qrs.notifications.contracts import NotificationEvent, NotificationPayload
from qrs.notifications.router import load_routes, route_event
from qrs.notifications.settings import load_settings
from qrs.notifications.store import NotificationStore, event_from_row


def preview(settings, directory=None):
    """逐类核对真实订阅和候选目标，列出旧队列中无法原样排空的投递。"""
    root = settings.config_root / "notifications"
    directory = directory or root
    config = load_settings(directory)
    deployments = Deployments(settings).all()
    known = {item.deployment_id: item for item in deployments}
    errors = []
    routes = []
    digests = {}
    if config.enabled:
        channels, routes = load_routes(directory)
        env = channel_environment(settings)
        digests = channel_digests(channels, env)
        for channel in channels:
            name = channel.channel_id
            try:
                target = env[channel.webhook_env]
                if channel.adapter == "feishu_webhook":
                    validate_webhook(target)
                else:
                    WebhookAdapter(target)
                if channel.secret_env and not env.get(channel.secret_env):
                    raise ValueError
                if list(digests.values()).count(digests[name]) != 1:
                    errors.append(dict(channel=name, reason="duplicate_target"))
            except (ValueError, KeyError, TypeError):
                errors.append(
                    dict(channel=name, reason="invalid_credentials_or_address")
                )
        for rule in routes:
            for identity in (
                rule.deployment_id
                if isinstance(rule.deployment_id, list)
                else [rule.deployment_id]
            ):
                if identity and identity not in known:
                    errors.append(dict(deployment=identity, reason="not_registered"))
        if set(config.deployments) - known.keys():
            errors.append(dict(reason="unknown_deployment_override"))
    baseline = None
    if (
        config.enabled
        and directory.resolve() != root.resolve()
        and (root / "settings.yaml").is_file()
    ):
        current = load_settings(root)
        if current.enabled:
            existing, rules = load_routes(root)
            baseline = (
                current,
                rules,
                channel_digests(existing, channel_environment(settings)),
            )
    cases = []

    def check(category, tier, instance=None, **meta):
        """同一事件走正式开关和路由，显示静默原因。"""
        event = NotificationEvent(
            event_id="preview",
            dedupe_key="preview",
            title="预览",
            category=category,
            alert_tier=tier,
            environment=instance.environment if instance else "platform",
            deployment_id=instance.deployment_id if instance else None,
            severity="error" if category == "health_alert" else "info",
            created_at=datetime.now(UTC),
            payload=NotificationPayload(metadata=meta),
        )
        sub = (
            config.subscription(
                instance.metadata.get("notifications"),
                deployment_id=instance.deployment_id,
            )
            if instance
            else None
        )
        enabled = config.enabled_for(event, sub)
        targets = route_event(event, routes) if enabled else []
        row = dict(
            source=event.source,
            category=category,
            tier=tier,
            deployment=event.deployment_id,
            targets=targets,
            reason="routed" if targets else "unmatched" if enabled else "disabled",
            **meta,
        )
        if instance and targets and baseline:
            current, rules, addresses = baseline
            options = current.subscription(
                instance.metadata.get("notifications"),
                deployment_id=instance.deployment_id,
            )
            approved = {
                addresses.get(k)
                for k in route_event(event, rules)
                if current.enabled_for(event, options)
            }
            if any(digests.get(k) not in approved for k in targets):
                errors.append(
                    dict(
                        deployment=instance.deployment_id,
                        category=category,
                        reason="recipient_expansion_requires_review",
                    )
                )
        cases.append(row)
        if enabled and not targets:
            errors.append(row)

    for item in deployments:
        check("order", "L1", item)
        check("health_alert", "L0", item)
        check("health_alert", "L2", item)
        for subtype in ("premarket", "close"):
            check("periodic_report", "L1", item, subtype=subtype)
    check("health_alert", "L2", pipeline_id="sample")
    check("health_alert", "L2", service_id="sample")
    for market in ("cn", "us", "commodities"):
        check("market_watch", "L2", market=market)
    queue = []
    path = settings.storage_root / "notifications.db"
    if path.is_file():
        with closing(
            NotificationStore(path, initialize=False).connect(readonly=True)
        ) as db:
            for row in db.execute("""SELECT d.*,e.* FROM deliveries d JOIN events e
              USING(event_id)
                WHERE d.state IN ('pending','sending')"""):
                event = event_from_row(dict(row))
                channel = row["channel_id"]
                action = "keep"
                if row["state"] == "sending":
                    action = "await_result"
                elif config.delivery_since and event.created_at < config.delivery_since:
                    action = "cancel"
                elif not config.enabled_for(event) or channel not in route_event(
                    event, routes
                ):
                    action = "cancel"
                elif "target_digest" not in row.keys() or row[
                    "target_digest"
                ] != digests.get(channel):
                    action = "target_changed"
                queue.append(
                    dict(delivery_id=row["delivery_id"], channel=channel, action=action)
                )
    if any(row["action"] != "keep" for row in queue):
        errors.append(dict(reason="queue_review_required"))
    return dict(
        valid=not errors,
        errors=errors,
        cases=cases,
        queue=queue,
        running_config=str(root),
        candidate=str(directory),
    )
