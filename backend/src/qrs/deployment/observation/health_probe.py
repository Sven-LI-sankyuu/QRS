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
from qrs.notifications.incidents import advance_incident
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
        config = load_settings(self.settings.config_root / "notifications")
        subscription = config.subscription(
            instance.metadata.get("notifications"), deployment_id=instance.deployment_id
        )
        path = self.root / f"{deployment_id}.json"
        previous = (
            read_json(path)
            if path.exists()
            else dict(schema_version=2, families={}, pending=[])
        )
        if previous.get("schema_version") != 2:
            raise ValueError("健康事故状态须先显式归档转换")
        for pending in previous.get("pending", []):
            emit_notification(
                NotificationEvent.model_validate(pending),
                settings=self.settings,
                subscription=subscription,
            )
        previous["pending"] = []
        enabled = config.enabled and subscription.enabled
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
                        break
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
            known = (
                code in checked
                if tier == "L0" and checked is not None
                else readable
                or source
                in {"ops", "notification_producer", "observer", "verification"}
            )
            if source == "market":
                coverage = "covered" if code == "market_minutes" else "valid"
                known = bool(
                    readable
                    and market.get("active")
                    and market.get("ok")
                    and old.get("connection") == market["connection"]
                    and old.get("release") == market["release"]
                    and all(
                        set(i.get("affected", ())) <= set(market[coverage])
                        for i in old.get("issues", ())
                    )
                )
            if source == "readiness":
                known = bool(
                    report.get("alerts")
                    and report.get("checks")
                    and all(c["state"] == "verified" for c in report["checks"])
                )
            if source == "ops":
                known = ops_known
            duty = source == "observation"
            observation = (observers or {}).get(code)
            if duty:
                if observers is not None and (
                    not observation or observation["state"] == "stopped"
                ):
                    families[family] = dict(
                        state="healthy",
                        incident_seq=old.get("incident_seq", 0),
                        closed_reason="observation_stopped",
                    )
                    continue
                known = bool(observation and observation["state"] == "verified")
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

            failing = True if affected else False if known else None
            value, edge = advance_incident(old, failing, now, immediate=tier == "L0")
            if source == "market" and affected:
                value.update(connection=market["connection"], release=market["release"])
            if duty and observation:
                value.update(
                    started=observation.get("started_at"),
                    release=observation["release"],
                )
            if failing is None and value["state"] != "healthy":
                retained.extend(
                    {**i, "verification_interrupted": True}
                    for i in old.get("issues", [])
                )
            if affected and tier == "L0" and not edge and old.get("issues"):
                before = {r for i in old["issues"] for r in i.get("references", [])}
                added = {r for i in affected for r in i.get("references", [])} - before
                if before and added:
                    value["incident_seq"] += 1
                    edge = "open"
            if affected:
                value["issues"] = affected
                value["root_cause"] = "；".join(row["message"] for row in affected)
            families[family] = value
            if (
                not enabled
                or not edge
                or (control["state"] != "active" and tier != "L0" and not duty)
            ):
                continue
            key = f"health:{deployment_id}:{family}:{value['incident_seq']}:{edge}"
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
                        subtype="recovery" if edge == "recovered" else edge,
                        incident_id=key,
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
            pending=pending,
            updated_at=now.isoformat(),
        )
        atomic_json(path, value)
        for event in pending:
            emit_notification(
                NotificationEvent.model_validate(event),
                settings=self.settings,
                subscription=subscription,
            )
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
        return specs, OpsStore.read(database), runtime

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
