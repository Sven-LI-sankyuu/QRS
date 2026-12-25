"""根据部署现行账户和运行事实独立巡检；按事故族保留稳定恢复及资金紧急升级。"""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.deployment.controls.controls import READ_ERRORS
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.query.trading_status import TradingStatusQuery
from qrs.io import read_json
from qrs.notifications import emit_notification
from qrs.notifications.contracts import NotificationEvent, NotificationPayload
from qrs.notifications.incidents import (
    advance_incident,
    close_incident,
    pending_changes,
)
from qrs.notifications.settings import load_settings
from qrs.ops.contracts import ServiceSpec
from qrs.ops.logs import last_error_line
from qrs.ops.store import OpsStore
from qrs.storage.atomic import atomic_json

SAFETY_CODES = {
    "risk_halt",
    "submission_unknown",
    "cancellation_unknown",
    "protection_missing",
    "protection_gap",
}


def account_responsibility(issue, now):
    """正常收尾留宽限；明确未知、保护不足及超过宽限的停机要求介入。"""
    if issue["code"] in SAFETY_CODES:
        return True
    if issue["code"] == "shutdown_pending":
        evidence = issue.get("evidence", {})
        if evidence.get("error") or evidence.get("requires_intervention"):
            return True
        at = (
            issue.get("observed_at") or evidence.get("started_at") or evidence.get("at")
        )
        return bool(at and (now - datetime.fromisoformat(at)).total_seconds() >= 60)
    return False


def _market_archive(root, deployment_id, family, old, successor, reason, now):
    """按原始事故内容保留最后一次核验，不用连接更替推断历史数据已补齐。"""
    import json

    identity = hashlib.sha256(
        json.dumps([family, old], sort_keys=True).encode()
    ).hexdigest()
    archive = root / "market_history" / deployment_id / (identity + ".json")
    if not archive.exists():
        atomic_json(
            archive,
            dict(
                family=family,
                previous=old,
                successor=successor,
                ended_at=now.isoformat(),
                reason=reason,
                historical_gap_resolved=False,
            ),
        )
    return identity


def _market_check(root, instance, family, old, market, readable, affected, now):
    """按当前会话重算故障。换代仅归档旧证据，连续稳定依然要在同一会话内核验。"""
    scope = {key: market.get(key) for key in ("release", "connection", "session_open")}
    scope["account_digest"] = getattr(instance, "account_digest", None)
    if not (
        readable and market.get("active") and scope["connection"] and scope["release"]
    ):
        return old, False
    changed = any(old.get(key) != value for key, value in scope.items())
    if changed and old.get("state", "healthy") != "healthy":
        if not market.get("recent", True):
            return old, False
        identity = _market_archive(
            root,
            instance.deployment_id,
            family,
            old,
            scope,
            "market_session_changed",
            now,
        )
        if (
            old.get("account_digest")
            and old["account_digest"] != scope["account_digest"]
        ):
            return dict(
                **scope,
                previous_market_record=identity,
                incident_seq=old.get("incident_seq", 0),
            ), False
        if affected:
            old = dict(incident_seq=old.get("incident_seq", 0))
        else:
            old = dict(
                old,
                state="open",
                recovered_at=None,
                flapping=False,
                failure_started_at=now.isoformat(),
                recent_failures=[],
                recovery_only=True,
                confirmed_before_change=old.get(
                    "confirmed_before_change", old["state"] != "suspecting"
                ),
            )
        old["previous_market_record"] = identity
    if affected and old.get("recovery_only"):
        old = dict(
            incident_seq=old.get("incident_seq", 0),
            previous_market_record=old["previous_market_record"],
        )
    old = {**old, **scope}
    minutes = family == "market:market_minutes:L2"
    evidence = set(market["covered" if minutes else "valid"])
    required = {
        symbol
        for issue in old.get("issues", [])
        for symbol in issue.get("affected", ())
    }
    if family == "market:market_funding:L2":
        evidence = set(market.get("funding_valid", ()))
    known = bool(
        market.get("ok")
        and market.get("recent", True)
        and required <= evidence
        and (not minutes or evidence)
    )
    return old, known


class HealthProbe:
    """发现全部部署的预期生产者和账户事故；通知故障不改变下单门禁。"""

    def __init__(self, settings: Settings, query: Any = None):
        """绑定同一工作区登记和只读状态。"""
        self.settings = settings
        self.registry = Deployments(settings)
        self.query = query or TradingStatusQuery(settings)
        self.root = settings.storage_root / "health_probes"
        self._ops_snapshot = None

    def tick(self, deployment_id: str, now: datetime | None = None):
        """先冻结事故边沿，再入箱；独立事故和严重程度分别去重。"""
        now = now or datetime.now(UTC)
        instance = self.registry.get(deployment_id)
        control = self.registry.control(deployment_id)
        try:
            config = load_settings(self.settings.config_root / "notifications")
            subscription = config.subscription(
                instance.metadata.get("notifications"),
                deployment_id=instance.deployment_id,
            )
        except Exception:
            logging.getLogger(__name__).exception("通知配置不可用，保留业务检查")
            config = subscription = None
        path = self.root / f"{deployment_id}.json"
        previous = (
            read_json(path)
            if path.exists()
            else dict(schema_version=2, families={}, pending=[])
        )
        if previous.get("schema_version") != 2:
            raise ValueError("健康事故状态须先显式归档转换")
        if previous.get("updated_at") and now < datetime.fromisoformat(
            previous["updated_at"]
        ):
            return previous
        enabled = bool(config and config.enabled and subscription.enabled)
        history = previous.get("history", [])
        observers = None
        checked = None
        readable = False
        market = {}
        report = {}
        try:
            status = self.query.status(deployment_id, include_probe=False)
            observers = status.get("observers", {})
            if (
                not observers
                and any(
                    family.startswith("observation:") for family in previous["families"]
                )
                and not (self.settings.config_root / "ops/services.yaml").is_file()
            ):
                observers = None
            health = status["health"]
            issues = list(health["active_issues"])
            market = health.get("market", {})
            report = status.get("readiness") or {}
            if report.get("alerts"):
                for check in report["checks"]:
                    if check.get("advisory"):
                        if (
                            check["name"] == "payment"
                            and report["phase"] == "preparing"
                            and check["state"] != "verified"
                        ):
                            issues.append(
                                dict(
                                    source="readiness",
                                    code="payment",
                                    severity="warning",
                                    message="盘前资金依赖需复核，仅影响依赖该资金的买入",
                                    evidence=check,
                                )
                            )
                        continue
                    if check["state"] in {
                        "failed",
                        "unknown",
                        "expired",
                        "mismatch",
                    } or (report["phase"] == "entry" and check["state"] != "verified"):
                        issues.append(
                            dict(
                                source="readiness",
                                code="preparation",
                                severity="warning",
                                message="时段准备待核对 " + check["name"],
                            )
                        )
            readable = health.get("observation_readable", True)
            checked = health.get("checked_codes")
            gate = status["execution_gate"]["state"]
        except READ_ERRORS as exc:
            issues = [
                dict(
                    source="observer",
                    code="missing",
                    message=f"核验中断（{type(exc).__name__}）",
                )
            ]
            gate = "unknown"
        try:
            issues.extend(self._service_issues(deployment_id))
            ops_known = True
        except READ_ERRORS as exc:
            ops_known = False
            issues.append(
                dict(
                    source="verification",
                    code="ops_unavailable",
                    message=f"进程状态不可读（{type(exc).__name__}）",
                )
            )
        if enabled and control["state"] == "active":
            target = self.root / f"producer-{deployment_id}.json"
            snapshot = read_json(target) if target.exists() else None
            age = (
                (now - datetime.fromisoformat(snapshot["updated_at"])).total_seconds()
                if snapshot
                else None
            )
            if (
                snapshot is None
                or snapshot.get("state") != "healthy"
                or not 0 <= age < 45
            ):
                issues.append(
                    dict(
                        source="notification_producer",
                        code="unavailable",
                        message="通知生产者从未启动"
                        if snapshot is None
                        else "通知生产失败："
                        + (snapshot.get("last_error") or "心跳已过期"),
                    )
                )
        for issue in issues:
            if issue["code"] == "shutdown_pending":
                waiting = previous.get("shutdown_pending_since") or now.isoformat()
                previous["shutdown_pending_since"] = waiting
                issue.setdefault("observed_at", waiting)
        if (
            checked is None and readable or checked and "shutdown_pending" in checked
        ) and not any(row["code"] == "shutdown_pending" for row in issues):
            previous.pop("shutdown_pending_since", None)
        interrupted = any(row["source"] == "verification" for row in issues)
        issues = [
            row
            for row in issues
            if control["state"] == "active"
            or row["source"] == "observation"
            or account_responsibility(row, now)
        ]
        families = previous.get("families", {})
        grouped = {}
        for issue in issues:
            tier = (
                "L0"
                if issue["code"] != "process_exit"
                and account_responsibility(issue, now)
                else "L2"
            )
            family = f"{issue['source']}:{issue['code']}:{tier}"
            grouped.setdefault(family, []).append(issue)
        retained = []
        pending = []
        for family in sorted(set(families) | set(grouped)):
            affected = grouped.get(family, [])
            old = families.get(family, {})
            source, code, tier = family.split(":")
            confirmed = old.get("state") in {"open", "flapping", "recovering"}
            if (
                control["state"] != "active"
                and tier != "L0"
                and source not in {"observation", "market"}
            ):
                if confirmed:
                    history.append(
                        dict(
                            family=family,
                            **close_incident(
                                old, now, "deployment_" + control["state"]
                            ),
                        )
                    )
                families[family] = dict(
                    state="healthy",
                    incident_seq=old.get("incident_seq", 0),
                    closed_reason="deployment_" + control["state"],
                )
                continue
            known = (
                code in checked
                if tier == "L0" and checked is not None
                else readable
                or source
                in {"ops", "notification_producer", "observer", "verification"}
            )
            if source == "market":
                if control["state"] == "ended":
                    if old.get("state", "healthy") != "healthy":
                        if confirmed:
                            history.append(
                                dict(
                                    family=family,
                                    **close_incident(old, now, "deployment_ended"),
                                )
                            )
                        archive = _market_archive(
                            self.root,
                            deployment_id,
                            family,
                            old,
                            None,
                            "deployment_ended",
                            now,
                        )
                        families[family] = dict(
                            state="healthy",
                            closed_reason="deployment_ended",
                            incident_seq=old.get("incident_seq", 0),
                            previous_market_record=archive,
                        )
                    continue
                # 陈旧的另一代样本可以提示本轮缺口，不能改写旧事故的原始归属。
                if (
                    old
                    and not market.get("recent", True)
                    and any(
                        old.get(name) != market.get(name)
                        for name in ("release", "connection", "session_open")
                    )
                ):
                    affected = []
                old, known = _market_check(
                    self.root,
                    instance,
                    family,
                    old,
                    market,
                    readable,
                    affected,
                    now,
                )
            if source == "readiness":
                known = bool(
                    report.get("alerts")
                    and report.get("checks")
                    and (
                        any(
                            c["name"] == "payment" and c["state"] == "verified"
                            for c in report["checks"]
                        )
                        if code == "payment"
                        else all(
                            c["state"] == "verified"
                            for c in report["checks"]
                            if not c.get("advisory")
                        )
                    )
                )
            if source == "ops":
                known = ops_known
            duty = source == "observation"
            observation = (observers or {}).get(code)
            if duty:
                if observers is not None and (
                    observation and observation["state"] == "stopped"
                ):
                    if confirmed:
                        history.append(
                            dict(
                                family=family,
                                **close_incident(old, now, "observation_stopped"),
                            )
                        )
                    families[family] = dict(
                        state="healthy",
                        incident_seq=old.get("incident_seq", 0),
                        closed_reason="observation_stopped",
                    )
                    continue
                known = bool(observation and observation["state"] == "verified")
                if (
                    observation
                    and old.get("release")
                    and observation.get("release") != old["release"]
                ):
                    if confirmed:
                        history.append(
                            dict(
                                family=family, **close_incident(old, now, "superseded")
                            )
                        )
                    old = dict(incident_seq=old.get("incident_seq", 0))
                if observation and (
                    old.get("started") != observation.get("started_at")
                    or old.get("release") != observation.get("release")
                ):
                    if old.get("state") == "recovering":
                        old, _ = advance_incident(old, None, now)
                if (
                    observation
                    and observation["state"] == "unknown"
                    and old.get("state") in {"recovering", "open", "flapping"}
                ):
                    affected = []

                if (
                    observation
                    and observation.get("at")
                    and old.get("snapshot_at")
                    and observation["at"] < old["snapshot_at"]
                ):
                    known = False
                    affected = []
            failing = True if affected else False if known else None
            value, edge = advance_incident(old, failing, now, immediate=tier == "L0")
            current_market_recovered = False
            if (
                source == "market"
                and edge == "recovered"
                and value.pop("recovery_only", False)
            ):
                current_market_recovered = True
                if not value.pop("confirmed_before_change"):
                    edge = None
            if duty and observation:
                value.update(
                    started=observation.get("started_at"),
                    release=observation["release"],
                    service_state=observation.get("process"),
                    snapshot_at=max(
                        observation.get("at") or "", old.get("snapshot_at") or ""
                    )
                    or None,
                )
            if source == "market" and value["state"] == "recovering":
                retained.append(
                    dict(
                        source="market",
                        code=code,
                        severity="warning",
                        recovery_phase="recovering",
                        message="当前行情正在核验连续恢复",
                    )
                )
            if failing is None and value["state"] != "healthy":
                if source == "market" and old.get("recovery_only"):
                    retained.append(
                        dict(
                            source="verification",
                            code=code + "_coverage",
                            severity="warning",
                            message="新会话尚未证实原受影响标的覆盖",
                            verification_interrupted=True,
                        )
                    )
                else:
                    retained.extend(
                        {**i, "verification_interrupted": True}
                        for i in old.get("issues", [])
                    )
            if edge == "recovered":
                history.append(dict(family=family, **close_incident(value, now)))
            if affected and tier == "L0" and not edge and old.get("issues"):
                before = {r for i in old["issues"] for r in i.get("references", [])}
                added = {r for i in affected for r in i.get("references", [])} - before
                if before and added:
                    value["change_seq"] = old.get("change_seq", 0) + 1
                    edge = "open"
            if affected and tier == "L0":
                refs = {r for i in affected for r in i.get("references", [])}
                before = old.get("responsibilities", {}) if confirmed else {}
                if known:
                    for ref in before.keys() - refs:
                        history.append(
                            dict(
                                family=family,
                                **close_incident(
                                    dict(old, responsibilities={ref: before[ref]}), now
                                ),
                            )
                        )
                value["responsibilities"] = (
                    {r: before.get(r, now.isoformat()) for r in refs}
                    if known
                    else {**before, **{r: before.get(r, now.isoformat()) for r in refs}}
                )
            if affected:
                value["issues"] = affected
                value["root_cause"] = "；".join(row["message"] for row in affected)
            if edge == "recovered":
                value.pop("responsibilities", None)
                value.pop("change_seq", None)
            families[family] = value
            if (
                not enabled
                or not edge
                or (control["state"] != "active" and tier != "L0" and not duty)
            ):
                continue
            key = f"health:{deployment_id}:{family}:{value['incident_seq']}:{edge}"
            incident = key
            if edge == "open" and value.get("change_seq"):
                key += f":{value['change_seq']}"
            safety = family.endswith(":L0")
            event = NotificationEvent(
                event_id=hashlib.sha256(key.encode()).hexdigest(),
                deployment_id=deployment_id,
                environment=instance.environment,
                category="health_alert",
                severity="info" if edge == "recovered" else "error",
                alert_tier="L0" if safety else "L2",
                title=("账户观察已恢复" if edge == "recovered" else "账户观察中断")
                if duty
                else {
                    "open": "账户风险" if safety else "运行故障",
                    "flapping": "震荡熔断",
                    "recovered": "运行恢复",
                }[edge],
                dedupe_key=key,
                created_at=now,
                expires_at=now + timedelta(hours=6),
                details_url=config.link("deployments/" + deployment_id),
                payload=NotificationPayload(
                    summary="账户快照已稳定更新，历史核对和交易权限单独确认。"
                    if duty and edge == "recovered"
                    else "当前行情会话已连续稳定，历史行情缺口单独核对。"
                    if current_market_recovered
                    else "先前异常已稳定恢复。"
                    if edge == "recovered"
                    else value["root_cause"],
                    metadata=dict(
                        **(
                            dict(
                                observation_service=code,
                                observation_release=value["release"],
                            )
                            if duty
                            else {}
                        ),
                        deployment_name=instance.name,
                        notification_options=instance.metadata.get("notifications", {}),
                        lifecycle=control["state"],
                        control_revision=control.get("revision"),
                        subtype="recovery" if edge == "recovered" else edge,
                        incident_id=incident,
                        execution_gate=gate,
                        root_cause=value.get("root_cause"),
                        account_responsibility=any(
                            account_responsibility(row, now)
                            for row in value.get("issues", [])
                        ),
                        started_at=value.get("started_at"),
                        duration_seconds=(
                            now - datetime.fromisoformat(value["started_at"])
                        ).total_seconds(),
                        failure_count=value.get("failure_count", 1),
                        issues=value.get("issues", []),
                        display_timezone=config.display_timezone,
                    ),
                ),
            )
            pending.append(event.model_dump(mode="json"))
        value = dict(
            **(
                {"shutdown_pending_since": previous["shutdown_pending_since"]}
                if previous.get("shutdown_pending_since")
                else {}
            ),
            schema_version=2,
            state="degraded"
            if issues or retained
            else "unknown"
            if not readable or interrupted or observers is None
            else "healthy",
            families=families,
            issues=[*issues, *retained],
            history=history,
            pending=pending_changes(
                previous.get("pending", []) if enabled else [], pending, now
            ),
            updated_at=now.isoformat(),
        )
        atomic_json(path, value)
        for event in value["pending"]:
            emit_notification(
                NotificationEvent.model_validate(event),
                settings=self.settings,
                subscription=subscription,
            )
        if value["pending"]:
            value["pending"] = []
            atomic_json(path, value)
        return value

    def _service_issues(self, deployment_id: str) -> list[dict[str, Any]]:
        """只读清单、运行表和错误日志，将归属进程的真实根因合并给部署。"""
        services, rows, runtime = self._ops_snapshot or self._read_services()
        specs = {
            spec.service_id: spec
            for spec in services
            if spec.deployment_id == deployment_id and not spec.observation_release
        }
        issues = []
        for row in rows:
            spec = specs.get(row["service_id"])
            if spec is None or row["desired_state"] == "stopped":
                continue
            if row["actual_state"] == "unverified":
                issues.append(
                    dict(
                        source="ops",
                        code="process_unverified",
                        message=row["last_error_summary"],
                        **row,
                    )
                )
                continue
            if row["actual_state"] not in {
                "crashed_locked",
                "circuit_open",
                "backing_off",
            }:
                continue
            reason = (
                last_error_line(runtime / "logs" / f"{spec.service_id}.log")
                or row["last_error_summary"]
                or "进程意外停止"
            )
            exit_code = row["last_exit_code"]
            message = f"{spec.display_name or '部署服务'}异常退出"
            if exit_code is not None:
                message += f"（退出码 {exit_code}）"
            issues.append(
                {
                    "source": "ops",
                    "code": "process_exit",
                    "message": message + "：" + reason,
                    **row,
                }
            )
        return issues

    def _read_services(self) -> tuple[list[ServiceSpec], list[dict[str, Any]], Path]:
        """每轮批量读取服务清单与单表投影，全部部署共享同一份快照。"""
        config_path = self.settings.config_root / "ops/services.yaml"
        if not config_path.exists():
            return [], [], self.settings.runtime_root
        from qrs.ops.configuration import load_config

        specs, database, runtime = load_config(config_path, settings=self.settings)
        from qrs.ops.query import service_rows

        rows = service_rows(
            OpsStore.read(database), {spec.service_id: spec for spec in specs}
        )
        return specs, rows, runtime

    def tick_all(self) -> dict[str, Any]:
        """逐部署隔离巡检错误并公开失败，不让一处故障遮住其他部署。"""
        failed = []
        try:
            self._ops_snapshot = self._read_services()
        except READ_ERRORS:
            self._ops_snapshot = None
            logging.getLogger(__name__).exception("进程状态不可读，逐部署独立巡检")
        for identity in self.registry.identities():
            try:
                self.tick(identity)
            except Exception as exc:
                logging.getLogger(__name__).exception("健康巡检失败：%s", identity)
                failed.append(
                    {
                        "deployment_id": identity,
                        "error_type": type(exc).__name__,
                    }
                )
        self._ops_snapshot = None
        result = {
            "state": "failed" if failed else "healthy",
            "updated_at": datetime.now(UTC).isoformat(),
            "errors": failed,
        }
        atomic_json(self.root / "service.json", result)
        return result
