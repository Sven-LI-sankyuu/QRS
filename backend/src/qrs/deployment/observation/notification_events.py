"""消费持久账户事实并冻结通知，自动发现全部部署，独立于交易循环补偿恢复。

首次启用先保存边界。事件原文与下一水位一起落盘，全部入箱成功后才清除待处理。
重启、暂停和发布交接均使用账户范围事实身份，通知失败不改变交易权限。
"""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.io import read_json
from qrs.notifications import emit_notification
from qrs.notifications.contracts import NotificationEvent, NotificationPayload
from qrs.notifications.settings import load_settings
from qrs.notifications.store import NotificationStore
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import ResourceBusy, exclusive_lock

from .notification_activation import activation_boundary, verify_subscription_routes
from .notification_sources import broker_entries, statement_entries

LOG = logging.getLogger(__name__)


def fact_identity(instance, entry_id: str) -> str:
    """成交和费用的身份绑定账户，保持跨部署、发布及报表补录去重。"""
    return (
        "account-fact:"
        + hashlib.sha256(
            f"{instance.environment}:{instance.account_digest}:{entry_id}".encode()
        ).hexdigest()
    )


class DeploymentEventProducer:
    """由维护服务巡查登记部署；没有策略的报表观察使用相同入口。"""

    def __init__(self, settings: Settings, query=None) -> None:
        """注入只读查询便于公开模拟及故障恢复验收。"""
        from qrs.deployment.query.deployment_history import DeploymentHistoryQuery

        self.settings = settings
        self.registry = Deployments(settings)
        self.query = query or DeploymentHistoryQuery(settings)
        self.root = settings.storage_root / "health_probes"

    def _flush(self, state: dict, path, subscription) -> None:
        """先恢复原文入箱；失败时保留完整待发批次，不能跳到下一来源。"""
        for value in state.get("pending", []):
            emit_notification(
                NotificationEvent.model_validate(value),
                settings=self.settings,
                subscription=subscription,
            )
        state["pending"] = []
        atomic_json(path, state)

    def _event(self, instance, control, fact: dict, recorded: str, now, config):
        """数值来自标准流水，成交时刻未知时明确保存日期精度。"""
        quantity = Decimal(fact.get("quantity") or "0")
        is_fill = fact["kind"] == "fill"
        if is_fill and (not quantity or fact.get("price") is None):
            raise ValueError("标准成交缺少数量或价格")
        occurred = (
            datetime.fromisoformat(fact["occurred_at"])
            if fact.get("occurred_at")
            else None
        )
        delay = max(0, (now - occurred).total_seconds() / 60) if occurred else None
        order = dict(
            kind="execution" if is_fill else "fee",
            exec_id=fact["entry_id"],
            symbol=fact.get("symbol"),
            quantity=float(abs(quantity)),
            quantity_text=format(abs(quantity), "f"),
            price_text=fact.get("price"),
            price=float(fact["price"]) if fact.get("price") is not None else None,
            side="buy" if quantity > 0 else "sell",
            currency=fact.get("price_currency") or "报价币种未核验",
            broker_at=fact.get("occurred_at"),
            recorded_at=recorded,
            notional_currency=fact["currency"],
            notional=float(fact["notional"])
            if fact.get("notional") is not None
            else None,
        )
        side = "买入" if quantity > 0 else "卖出"
        summary = (
            f"{side} {abs(quantity):f} 单位 {fact.get('symbol')} "
            f"@ {fact.get('price')} {fact.get('price_currency') or '报价币种未核验'}。"
            if is_fill
            else f"成交费用已确认：{fact['commission']} {fact['currency']}。"
        )
        if not occurred:
            summary += f"官方成交日期 {fact['trade_date']}，未提供可核验的日内时刻。"
        identity = fact_identity(instance, fact["entry_id"])
        return NotificationEvent(
            event_id=identity,
            dedupe_key=identity,
            deployment_id=instance.deployment_id,
            environment=instance.environment,
            category="order",
            severity="info",
            alert_tier="L1",
            title="成交确认" if is_fill else "费用确认",
            created_at=occurred or datetime.fromisoformat(recorded),
            expires_at=now + timedelta(hours=24),
            details_url=config.link("deployments/" + instance.deployment_id),
            payload=NotificationPayload(
                summary=summary,
                metrics=[
                    dict(
                        label="实际费用",
                        value=fact.get("commission"),
                        unit=fact.get("commission_currency") or fact["currency"],
                    )
                ],
                metadata=dict(
                    deployment_name=instance.name,
                    notification_options=instance.metadata.get("notifications", {}),
                    lifecycle=control["state"],
                    account_responsibility=True,
                    subtype="fill" if is_fill else "fee",
                    order=order,
                    fact=fact,
                    discovered_at=now.isoformat(),
                    sync_delay_minutes=delay if delay and delay >= 10 else None,
                    time_precision="instant" if occurred else "date",
                    display_timezone=config.display_timezone,
                ),
            ),
        )

    def _existing_event(self, instance, identity: str) -> NotificationEvent | None:
        """账户去重先读已冻结事件；路由变化不会补造另一份成交消息。"""
        database = self.settings.storage_root / "notifications.db"
        if not database.is_file():
            return None
        from contextlib import closing

        with closing(
            NotificationStore(database, initialize=False).connect(readonly=True)
        ) as db:
            from qrs.notifications.store import event_from_row

            row = db.execute(
                "SELECT * FROM events WHERE event_id=?",
                (fact_identity(instance, identity),),
            ).fetchone()
            return event_from_row(dict(row)) if row else None

    def tick(self, deployment_id: str, now: datetime | None = None) -> dict:
        """持续扫描标准账本，暂停仍保存晚到成交和账户责任事实。"""
        now = now or datetime.now(UTC)
        instance = self.registry.get(deployment_id)
        control = self.registry.control(deployment_id)
        config = load_settings(self.settings.config_root / "notifications")
        subscription = config.subscription(
            instance.metadata.get("notifications"), deployment_id=instance.deployment_id
        )
        config_path = self.settings.config_root / "notifications/settings.yaml"
        configured_at = (
            datetime.fromtimestamp(config_path.stat().st_mtime, UTC)
            if config_path.is_file()
            else now
        )
        enabled_at = activation_boundary(
            self.settings, now, config.enabled, configured_at=configured_at
        )
        boundary_at = max(enabled_at, instance.created_at)
        path = self.root / f"producer-{deployment_id}.json"
        with exclusive_lock(path.with_suffix(".lock")):
            state = (
                read_json(path)
                if path.exists()
                else dict(
                    schema_version=2,
                    activation_at=boundary_at.isoformat(),
                    cursor=0,
                    statements=[],
                    periods={},
                    pending=[],
                )
            )
            if state.get("schema_version") != 2:
                raise ValueError("部署通知来源状态需要显式归档后重新启用")
            atomic_json(path, state)
            if (
                control["state"] != "active"
                or not config.enabled
                or not subscription.enabled
            ):
                state.update(next_reports={}, late_reports=[])
            if not config.enabled or not subscription.enabled:
                database = self.settings.storage_root / "notifications.db"
                if database.is_file():
                    NotificationStore(database).suppress_pending(
                        "deployment_notifications_disabled", deployment_id=deployment_id
                    )
                state.update(
                    state="disabled",
                    updated_at=now.isoformat(),
                    disabled_at=now.isoformat(),
                )
                atomic_json(path, state)
                return state
            verify_subscription_routes(
                self.settings.config_root / "notifications", instance, subscription, now
            )
            if (
                state.get("disabled_at")
                or datetime.fromisoformat(state["activation_at"]) < enabled_at
            ):
                state["activation_at"] = max(
                    boundary_at,
                    configured_at if state.get("disabled_at") else enabled_at,
                    datetime.fromisoformat(
                        state.get("disabled_at") or state["activation_at"]
                    ),
                ).isoformat()
                state.pop("disabled_at", None)
            atomic_json(path, state)
            self._flush(state, path, subscription)
            facts = []
            for sequence, fact, recorded in broker_entries(
                self.settings, instance, state["cursor"]
            ):
                state["cursor"] = sequence
                facts.append((fact, recorded))
            published = None
            try:
                published = self.query.published(deployment_id)
            except FileNotFoundError:
                if instance.metadata.get("observation_source") == "statement":
                    raise
            if published and published.get("statement_sources"):
                official, digests = statement_entries(
                    self.settings, instance, published, state["statements"]
                )
                facts.extend(official)
                state["statements"].extend(digests)
            generated = []
            staged = set()
            boundary = datetime.fromisoformat(state["activation_at"])
            for fact, recorded in facts:
                if datetime.fromisoformat(recorded) < boundary or fact["kind"] not in {
                    "fill",
                    "fee",
                }:
                    continue
                if fact["kind"] == "fee" and not fact.get("linked_entry_id"):
                    continue
                fact_at = (
                    datetime.fromisoformat(fact["occurred_at"])
                    if fact.get("occurred_at")
                    else None
                )
                historical = (
                    fact_at < boundary
                    if fact_at
                    else fact.get("trade_date", "9999")
                    < boundary.astimezone(ZoneInfo(instance.timezone))
                    .date()
                    .isoformat()
                )
                if historical and not (
                    fact["kind"] == "fee"
                    and self._existing_event(instance, fact["linked_entry_id"])
                ):
                    continue
                owners = [
                    candidate
                    for candidate in self.registry.all()
                    if (candidate.environment, candidate.account_digest)
                    == (instance.environment, instance.account_digest)
                ]
                # 日期级原件必须整日归属唯一，禁止用接收时间推断所属部署。
                if fact_at:
                    left, right = (
                        (datetime.fromisoformat(t) for t in fact["time_candidates"])
                        if fact.get("time_candidates")
                        else (fact_at, fact_at)
                    )
                else:
                    left = datetime.fromisoformat(fact["trade_date"]).replace(
                        tzinfo=ZoneInfo(instance.timezone)
                    )
                    right = left + timedelta(days=1) - timedelta(microseconds=1)
                owners = [self.registry.bounded(v.deployment_id) for v in owners]
                possible = [
                    v
                    for v in owners
                    if v.started_at <= right
                    and (v.end_exclusive is None or v.end_exclusive > left)
                ]
                if (
                    len(possible) != 1
                    or possible[0].deployment_id != deployment_id
                    or possible[0].started_at > left
                    or (
                        possible[0].end_exclusive is not None
                        and possible[0].end_exclusive <= right
                    )
                ):
                    continue
                identity = fact["entry_id"]
                if identity in staged:
                    continue
                previous_event = self._existing_event(instance, identity)
                if previous_event:
                    old_fact = previous_event.payload.metadata.get("fact", {})
                    if (
                        fact["kind"] != "fill"
                        or fact.get("commission") is None
                        or old_fact.get("commission") is not None
                    ):
                        continue
                    fee_id = (
                        identity.replace("ibkr-execution:", "ibkr-fee:", 1)
                        if identity.startswith("ibkr-execution:")
                        else "commission:" + identity
                    )
                    if fee_id in staged or self._existing_event(instance, fee_id):
                        continue
                    fact = {
                        **fact,
                        "entry_id": fee_id,
                        "kind": "fee",
                        "linked_entry_id": identity,
                    }
                    identity = fee_id
                event = self._event(instance, control, fact, recorded, now, config)
                staged.add(identity)
                generated.append(event.model_dump(mode="json"))
            state["pending"] = generated
            state.update(state="healthy", updated_at=now.isoformat(), last_error=None)
            atomic_json(path, state)
            self._flush(state, path, subscription)
            if control["revision"] > 1 or control["state"] != "active":
                database = self.settings.storage_root / "notifications.db"
                if database.exists():
                    NotificationStore(database).cancel_deployment(
                        deployment_id,
                        control["revision"] if control["state"] == "active" else None,
                    )
            if control["state"] == "active":
                from .notification_schedule import produce_periods

                produce_periods(
                    self,
                    instance,
                    state,
                    path,
                    now,
                    config,
                    subscription,
                    published,
                    control["revision"],
                )
            return state

    def tick_all(self, now: datetime | None = None) -> dict:
        """新登记自动发现，逐部署隔离配置及来源错误并公布失败。"""
        now = now or datetime.now(UTC)
        failures = []
        late = {}
        instances = self.registry.all()
        config = load_settings(self.settings.config_root / "notifications")
        path = self.settings.config_root / "notifications/settings.yaml"
        activated = activation_boundary(
            self.settings,
            now,
            config.enabled,
            configured_at=datetime.fromtimestamp(path.stat().st_mtime, UTC)
            if path.is_file()
            else None,
        )
        unknown = set(config.deployments) - {
            instance.deployment_id for instance in instances
        }
        if unknown:
            raise ValueError("通知覆盖项引用未登记部署：" + ",".join(sorted(unknown)))
        for instance in instances:
            try:
                result = self.tick(instance.deployment_id, now)
                if result.get("late_reports"):
                    late[instance.deployment_id] = result["late_reports"]
            except ResourceBusy:
                failures.append(
                    dict(
                        deployment_id=instance.deployment_id,
                        error_type="ResourceBusy",
                        message="生产者由另一轮巡查持有",
                    )
                )
            except Exception as exc:
                LOG.exception("部署通知生产失败：%s", instance.deployment_id)
                path = self.root / f"producer-{instance.deployment_id}.json"
                if path.exists():
                    try:
                        old = read_json(path)
                        if not isinstance(old, dict):
                            raise TypeError("部署通知进度应为对象")
                    except (ValueError, OSError, TypeError) as error:
                        failures.append(
                            dict(
                                deployment_id=instance.deployment_id,
                                error_type=type(error).__name__,
                                message="部署通知进度不可读",
                            )
                        )
                        continue
                    atomic_json(
                        path,
                        {
                            **old,
                            "state": "failed",
                            "updated_at": now.isoformat(),
                            "last_error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    )
                failures.append(
                    dict(
                        deployment_id=instance.deployment_id,
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                )
        value = dict(
            state="failed" if failures else "healthy",
            updated_at=now.isoformat(),
            errors=failures,
            late_reports=late,
            activation_at=activated.isoformat(),
        )
        atomic_json(self.root / "producers.json", value)
        return value
