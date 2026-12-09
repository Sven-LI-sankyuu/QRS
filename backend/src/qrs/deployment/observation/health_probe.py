"""独立巡检部署事实与归属服务，确认故障、合并震荡并等待稳定恢复。

巡检只消费登记、标准状态与生产者心跳，不连接券商或控制交易。
每个部署保存一份完整投影及待发事件，发送守护进程不承担健康判断。
故障确认六十秒、恢复稳定一百二十秒，原始状态及下单门禁始终保留。
"""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.query.trading_status import TradingStatusQuery
from qrs.io import read_json, read_yaml
from qrs.notifications import emit_notification
from qrs.notifications.contracts import (
    NotificationEvent,
    NotificationPayload,
)
from qrs.notifications.incidents import advance_incident
from qrs.notifications.store import NotificationStore
from qrs.ops.contracts import ServiceSpec
from qrs.ops.logs import last_error_line
from qrs.ops.store import OpsStore
from qrs.storage.atomic import atomic_json


class HealthProbe:
    """独立运行的通用健康生产者，按真实异常集合识别故障与恢复。"""

    def __init__(self, settings: Settings, query: Any = None) -> None:
        """绑定同一实例登记与独立巡检投影。"""
        self.settings = settings
        self.registry = Deployments(settings)
        self.query = query or TradingStatusQuery(settings)
        self.root = settings.storage_root / "health_probes"
        self._ops_snapshot: (
            tuple[list[ServiceSpec], list[dict[str, Any]], Path] | None
        ) = None

    def _broker_health(self, identity: str, now: datetime) -> dict[str, Any]:
        """只读核对授权观察、连接恢复与维护窗口，保留需要人工处理的业务事实。"""
        from qrs.deployment.definition.manifest import (
            find_deployment_manifest,
            load_deployment_manifest,
        )

        deployment = self.registry.get(identity)
        if deployment.metadata.get("observation_source") == "statement":
            return {"issues": [], "observing": False, "maintenance": False}
        try:
            manifest = load_deployment_manifest(
                find_deployment_manifest(self.settings, identity)
            )
        except ValueError:
            if not deployment.metadata.get("broker_manifest"):
                return {"issues": [], "observing": False, "maintenance": False}
            raise
        window = manifest.daily_restart_window
        return {
            "issues": [],
            "observing": True,
            "maintenance": bool(window and window.contains(now)),
        }

    def tick(self, deployment_id: str, now: datetime | None = None) -> dict[str, Any]:
        """先持久化健康边沿，再投递事件；未完成入库的事件下轮按原文重试。"""
        fixed_now = now
        now = now or datetime.now(UTC)
        instance = self.registry.get(deployment_id)
        control = self.registry.control(deployment_id)
        path = self.root / f"{deployment_id}.json"
        previous = read_json(path) if path.exists() else {}
        broker = (
            self._broker_health(deployment_id, now)
            if control["state"] != "ended"
            else {"issues": [], "observing": False, "maintenance": False}
        )
        monitoring = control["state"] == "paused" and broker["observing"]
        if control["state"] in {"paused", "ended"} and not monitoring:
            database = self.settings.storage_root / "notifications.db"
            if database.exists():
                NotificationStore(database, initialize=False).cancel_deployment(
                    deployment_id, all_categories=True
                )
            value = {
                "state": "inactive",
                "incident_seq": previous.get("incident_seq", 0),
                "issues": [],
                "pending": [],
                "updated_at": now.isoformat(),
            }
            atomic_json(path, value)
            return value
        if monitoring:
            database = self.settings.storage_root / "notifications.db"
            if database.exists():
                NotificationStore(database, initialize=False).cancel_deployment(
                    deployment_id, all_categories=True, preserve_health_alerts=True
                )
        for pending in previous.get("pending", []):
            emit_notification(
                NotificationEvent.model_validate(pending), settings=self.settings
            )
        try:
            status = self.query.status(deployment_id, include_probe=False)
            issues = list(status["health"]["active_issues"])
            gate = status["execution_gate"]["state"]
        except FileNotFoundError:
            issues = [
                {
                    "source": "observer",
                    "code": "missing",
                    "message": "部署尚无已发布观察",
                }
            ]
            gate = "unknown"
        issues.extend(self._service_issues(deployment_id))
        issues.extend(broker["issues"])
        target = self.root / f"producer-{deployment_id}.json"
        snapshot = read_json(target) if target.exists() else None
        now = fixed_now or datetime.now(UTC)
        if snapshot:
            age = (now - datetime.fromisoformat(snapshot["updated_at"])).total_seconds()
            if snapshot["state"] != "healthy" or not 0 <= age < 45:
                issues.append(
                    {
                        "source": "notification_producer",
                        "code": "unavailable",
                        "message": "部署通知生产失败："
                        + (snapshot.get("message") or "心跳已过期"),
                        "last_updated_at": snapshot["updated_at"],
                        "age_seconds": age,
                        "error_type": snapshot.get("error_type"),
                        "error_message": snapshot.get("message"),
                    }
                )
        critical = any(row.get("code") == "execution_disarmed" for row in issues)
        manual = any(row.get("code") == "manual_login_required" for row in issues)
        maintenance = bool(
            broker["maintenance"]
            and all(
                row.get("source")
                in {"service", "watchdog", "execution", "market", "broker_connection"}
                for row in issues
            )
            and all(
                row.get("code")
                in {
                    "producer_failed",
                    "execution_unconfirmed",
                    "runner_stopped",
                    "market_session_conflict",
                }
                for row in issues
            )
        )
        value, edge = advance_incident(
            previous,
            bool(issues),
            now,
            immediate=critical or manual,
            confirmation_seconds=300 if maintenance else 60,
        )
        value["maintenance_state"] = "maintenance_reconnect" if maintenance else None
        root_cause = "；".join(
            row["message"] for row in issues if row.get("source") == "ops"
        )
        root_cause = root_cause or "；".join(row["message"] for row in issues[:3])
        value["issues"] = issues
        if issues:
            value["notification_issues"] = issues
            value["root_cause"] = root_cause
        if edge:
            key = f"health:{deployment_id}:{value['incident_seq']}:{edge}"
            duration = value.get("fault_duration_seconds", 0)
            if value.get("failure_started_at"):
                duration += (
                    now - datetime.fromisoformat(value["failure_started_at"])
                ).total_seconds()
            event = NotificationEvent(
                event_id=hashlib.sha256(key.encode()).hexdigest(),
                deployment_id=deployment_id,
                environment=instance.environment,
                category="health_alert",
                severity="info" if edge == "recovered" else "error",
                alert_tier=("L0" if critical else "L2" if monitoring else None),
                title={
                    "open": "运行故障",
                    "flapping": "震荡熔断",
                    "recovered": "运行恢复",
                }[edge],
                dedupe_key=key,
                created_at=now,
                expires_at=now + timedelta(hours=6),
                details_url="http://localhost:16888/deployments/" + deployment_id,
                payload=NotificationPayload(
                    summary="先前异常已解除。" if edge == "recovered" else root_cause,
                    metadata={
                        "deployment_name": instance.name,
                        "lifecycle": control["state"],
                        "subtype": "recovery" if edge == "recovered" else edge,
                        "incident_id": key,
                        "execution_gate": gate,
                        "root_cause": value.get("root_cause"),
                        "started_at": value["started_at"],
                        "duration_seconds": duration,
                        "failure_count": value.get("failure_count", 1),
                        "issues": value.get("notification_issues", []),
                        "automatic_retry": next(
                            (
                                row["automatic_retry"]
                                for row in issues
                                if "automatic_retry" in row
                            ),
                            None,
                        ),
                    },
                ),
            )
            value["pending"] = [event.model_dump(mode="json")]
        atomic_json(path, value)
        if value["pending"]:
            for pending in value["pending"]:
                emit_notification(
                    NotificationEvent.model_validate(pending), settings=self.settings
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
            if spec.deployment_id == deployment_id
        }
        issues = []
        for row in rows:
            spec = specs.get(row["service_id"])
            if spec is None or row["desired_state"] == "stopped":
                continue
            if (
                row["actual_state"]
                not in {"crashed_locked", "circuit_open", "backing_off"}
                or row["last_exit_code"] == 0
            ):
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
        config = read_yaml(config_path)
        root = (config_path.parent / config["root"]).resolve()
        runtime = Path(config["runtime"].replace("{root}", str(root)))
        database = Path(config["database"].replace("{root}", str(root)))
        return (
            [ServiceSpec.model_validate(row) for row in config["services"]],
            OpsStore.read(database),
            runtime,
        )

    def tick_all(self) -> dict[str, Any]:
        """逐部署隔离巡检错误并公开失败，不让一处故障遮住其他部署。"""
        failed = []
        self._ops_snapshot = self._read_services()
        for instance in self.registry.all():
            try:
                self.tick(instance.deployment_id)
            except Exception as exc:
                logging.getLogger(__name__).exception(
                    "健康巡检失败：%s", instance.deployment_id
                )
                failed.append(
                    {
                        "deployment_id": instance.deployment_id,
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
