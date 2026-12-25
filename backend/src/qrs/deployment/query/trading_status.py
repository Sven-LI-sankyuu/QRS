"""只读取控制、已发布轻量视图和心跳，统一投影部署的三维状态。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.deployment.controls.controls import READ_ERRORS, account_evidence
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.observation.observation_contracts import (
    read_generation,
)
from qrs.io import FileIdentity, file_identity, read_json
from qrs.strategy.definition.registry import strategy_read_descriptor

ACCOUNT_VIEW_VERSION = 5


@lru_cache(maxsize=128)
def _json(path: Path, identity: FileIdentity) -> dict[str, Any]:
    """文件身份未变时复用解析；损坏内容不进入缓存。"""
    return read_json(path)


def read_status_file(path: Path) -> dict[str, Any] | None:
    """缺文件明确保留未知，已有文件格式错误直接暴露。"""
    if not path.is_file():
        return None
    return _json(path, file_identity(path))


@lru_cache(maxsize=32)
def _generation(
    directory: Path, pointer_identity: FileIdentity, view_identity: FileIdentity
) -> dict[str, Any]:
    """按轻量清单身份核验一次发布，不接触历史 Parquet。"""
    try:
        return read_generation(directory)
    except (KeyError, TypeError) as exc:
        raise ValueError("观察代清单或内容结构损坏") from exc


def published_status(settings: Settings, deployment_id: str) -> dict[str, Any]:
    """锁定当前轻量观察代，摘要核验和目录穿越检查沿用原契约。"""
    directory = settings.storage_root / "deployment_views" / deployment_id
    pointer_path = directory / "latest.json"
    pointer = read_status_file(pointer_path)
    if pointer is None:
        raise FileNotFoundError("部署尚无已发布观察")
    generation = pointer.get("generation") if isinstance(pointer, dict) else None
    if not isinstance(generation, str) or not generation.isalnum():
        raise ValueError("观察代标识无效")
    return _generation(
        directory,
        file_identity(pointer_path),
        file_identity(directory / "generations" / generation / "view.json"),
    )


def _fields(value: dict[str, Any]) -> list[dict[str, Any]]:
    """将扩展事实转为同构字段，不在前端加入策略名称分支。"""
    return [
        {"label": key, "value": item} for key, item in value.items() if item is not None
    ]


def _cash_warnings(report: dict[str, Any] | None) -> list[str]:
    """把已有人工确认的现金警告保留为独立事实，不进入阻断错误。"""
    messages = []
    for row in (report or {}).get("differences", []):
        if (
            row.get("severity") == "warning"
            and row.get("authorization_sha256")
            and row.get("explanation")
        ):
            amount = Decimal(str(row["actual"])) - Decimal(str(row["expected"]))
            messages.append(
                f"{row['explanation']}（{row['identity']} 差额 {amount:+f}）"
            )
    return messages


class TradingStatusQuery:
    """在一个入口归并生命周期、下单门禁和观察健康，保持事实正交。"""

    def __init__(self, settings: Settings) -> None:
        """绑定只读登记和发布根目录。"""
        self.settings = settings
        self.registry = Deployments(settings)

    def status(
        self, deployment_id: str, *, include_probe: bool = True
    ) -> dict[str, Any]:
        """返回轻量状态与内容版本，所有业务判断只在后端执行。"""
        instance = self.registry.get(deployment_id)
        try:
            result = self._observation(instance)
        except FileNotFoundError:
            result = self._unpublished(instance, "观察尚未发布或文件缺失")
            if (
                not (
                    self.settings.storage_root
                    / "deployment_views"
                    / deployment_id
                    / "latest.json"
                ).exists()
                and result["lifecycle"] != "active"
            ):
                result["health"]["active_issues"] = []
                result["health"]["warnings"] = ["尚无已发布观察，观察状态未知"]
        except READ_ERRORS as exc:
            result = self._unpublished(
                instance, f"观察核验中断（{type(exc).__name__}）"
            )
        result = account_status(
            self.settings, self.registry, result, instance, include_probe=include_probe
        )

        from qrs.deployment.observation.observation_duty import observations

        from .readiness import ERRORS, readiness

        try:
            observed = observations(self.settings, instance)
        except ERRORS:
            observed = None
        result["observers"] = observed
        health = result["health"]
        if observed is None:
            health["observation_readable"] = False
            health["warnings"].append("观察服务清单无法核验")
            if health["status"] == "ok":
                health["status"] = "degraded"
        elif observed:
            required = [v for v in observed.values() if v["state"] != "stopped"]
            if required:
                health["observation_readable"] = all(
                    v["state"] == "verified" for v in required
                )
                health["active_issues"] = [
                    i
                    for i in health["active_issues"]
                    if i["code"]
                    not in {"account_data_lagging", "broker_or_observer_unavailable"}
                ]
            for item in required:
                if item["state"] not in ("pending", "verified"):
                    health["active_issues"].append(
                        dict(
                            source="observation",
                            code=item["service"],
                            message="完整快照无法归属到本次观察进程"
                            if item.get("last_complete_at")
                            and item["state"] == "unknown"
                            else "持续观察未取得有效快照",
                            observed_at=item.get("at") or item.get("last_complete_at"),
                        )
                    )
                    if health["status"] == "ok":
                        health["status"] = "degraded"
            if (
                any(v["state"] != "verified" for v in required)
                and result["execution_gate"]["state"] == "armed"
            ):
                result["execution_gate"] = dict(
                    state="blocked",
                    block_reasons=[
                        dict(code="observation_unverified", message="持续观察未核实")
                    ],
                )

        try:
            report = readiness(self.settings, instance, result)
        except ERRORS:
            report = dict(phase="unknown", alerts=False, checks=[])
        if report is not None:
            result["readiness"] = report
        return result

    def _observation(self, instance):
        """核对发布身份并读取观察，账户账本由外层独立核对。"""
        deployment_id = instance.deployment_id
        published = published_status(self.settings, deployment_id)
        if (
            not isinstance(published, dict)
            or not isinstance(published.get("execution_view"), dict)
            or not {"instance", "execution_view", "revision", "deployment_id"}
            <= published.keys()
        ):
            raise ValueError("观察清单字段不完整")
        if Deployment.model_validate(published["instance"]) != instance:
            from qrs.deployment.definition.strategy_binding import (
                validate_bound_observation,
            )

            validate_bound_observation(self.registry, instance, published["instance"])
        if published["execution_view"].get("observation_source") == "broker":
            from qrs.deployment.observation.broker_observation import broker_status

            result = broker_status(self.settings, published)
        elif published["execution_view"].get("observation_source") == "statement":
            from qrs.deployment.observation.statement_observation import (
                statement_status,
            )

            result = statement_status(self.settings, published)
            result["observation_source"] = "statement"
            result["data_revision"] += f":{ACCOUNT_VIEW_VERSION}"
        else:
            raise ValueError("未识别的部署观察合同，请离线转换旧工件")
        return result

    def _unpublished(self, instance: Deployment, reason: str) -> dict[str, Any]:
        """新登记明确显示缺观察事实，资金和收益保持空值。"""
        control = self.registry.control(instance.deployment_id)
        state = {
            "deployment_id": instance.deployment_id,
            "strategy_name": strategy_read_descriptor(
                self.settings, instance.strategy_id
            )[0].name
            if instance.strategy_id
            else "账户观察",
            "name": instance.name,
            "strategy_id": instance.strategy_id,
            "environment": instance.environment,
            "observation_source": instance.metadata.get(
                "observation_source", "execution"
            ),
            "lifecycle": control["state"],
            "execution_gate": {
                "state": "blocked" if control["state"] == "active" else "disarmed",
                "block_reasons": [
                    {"code": "unpublished", "message": "尚无已核验观察事实"}
                ],
            },
            "health": {
                "status": "offline",
                "active_issues": [
                    {
                        "source": "observer",
                        "code": "missing",
                        "severity": "warning",
                        "message": reason,
                    }
                ],
                "observer_updated_at": None,
                "warnings": [],
            },
            "revision": 0,
            "data_revision": "unpublished:" + str(control["revision"]),
            "view_revision": "0",
            "as_of": None,
            "generated_at": control["updated_at"],
            "extensions": [],
            "notification": {"status": "unknown", "as_of": None},
            "capabilities": {"candidates": False},
        }
        return state


def account_status(
    settings, registry, state: dict, instance: Deployment, *, include_probe=True
) -> dict:
    """已知风险持续阻断，按各自事实来源确认解除，投递状态独立展示。"""
    from qrs.notifications.query.status import pipeline_status

    now = datetime.now(UTC).isoformat()
    probe_path = (
        settings.storage_root / "health_probes" / f"{instance.deployment_id}.json"
    )
    try:
        previous = (read_status_file(probe_path) or {}).get("families", {})
        probe_error = None
    except READ_ERRORS as exc:
        previous = {}
        probe_error = "巡检记录不可读（" + type(exc).__name__ + "）"
    market = {}
    control, issues, checked, errors = account_evidence(
        settings, instance, registry, previous, market=market
    )
    if probe_error:
        errors["probe"] = probe_error
    gate = state["execution_gate"]
    health = state["health"]
    observed = state["revision"] != 0
    if control and control.state == "halted":
        at = control.triggered_at.isoformat() if control.triggered_at else None
        gate = {
            "state": "blocked",
            "block_reasons": [
                *gate["block_reasons"],
                {"code": "account_halted", "message": control.reason or "账户已停单"},
            ],
        }
        for item in issues:
            if item["source"] == "account":
                item.update(message="账户已停单，" + item["message"], halted_at=at)
        if control.trigger_source not in {None, "manual"}:
            issues.insert(
                0,
                dict(
                    source="risk",
                    severity="error",
                    code="risk_halt",
                    scope="account",
                    message=f"账户风控已停止新增订单：{control.reason}",
                    observed_at=at,
                ),
            )
    for item in issues:
        item["checked_at"] = now
        if item.get("references"):
            item["evidence_gap"] = "缺少能唯一关联原请求的券商回执"

    for name, old in previous.items():
        source, code, tier = name.split(":")
        if (
            tier != "L0"
            or old["state"] == "healthy"
            or code in checked
            or any(i["code"] == code for i in issues)
        ):
            continue
        if "ledger" not in errors:
            errors.setdefault(code, "上次风险尚缺解除证据")
        if include_probe:
            issues.extend(
                {**item, "verification_interrupted": True}
                for item in old.get("issues", [])
            )
    for key, reason in errors.items():
        issues.append(
            dict(
                source="verification",
                code=key + "_unavailable",
                severity="error",
                message=reason,
            )
        )
    if issues:
        gate = {
            "state": "blocked",
            "block_reasons": [
                *gate["block_reasons"],
                *({"code": i["code"], "message": i["message"]} for i in issues),
            ],
        }
    if market and state["lifecycle"] == "active":
        from qrs.deployment.observation.market_health import market_status

        result = market_status(market, datetime.fromisoformat(now))
        state["extensions"] = [*state["extensions"], result["extension"]]
        health["market"] = dict(result, release=market["release"])
        issues.extend(result["issues"])
        if include_probe:
            from qrs.deployment.observation.market_health import pending_market_checks

            issues.extend(pending_market_checks(previous, health["market"]))
    for item in health["active_issues"]:
        if state["lifecycle"] != "active" and item["code"] in {
            "broker_or_observer_unavailable",
            "account_data_lagging",
        }:
            continue
        issues.append(item)
    for item in issues:
        family = previous.get(f"{item['source']}:{item['code']}:L0", {})

        sequence = family.get("incident_seq", 0) + int(
            family.get("state", "healthy") == "healthy"
        )
        if item.get("references"):
            before = {
                ref
                for old in family.get("issues", [])
                for ref in old.get("references", [])
            }
            if (
                before
                and set(item["references"]) - before
                and family.get("state") != "healthy"
            ):
                sequence += 1
        item["episode"] = hashlib.sha256(str(sequence).encode()).hexdigest()[:16]
    if include_probe:
        for item in issues:
            if refs := item.pop("references", None):
                item["pending_count"] = len(refs)
                item["pending_ids"] = [
                    hashlib.sha256(
                        f"{instance.environment}:{instance.account_digest}:{ref}".encode()
                    ).hexdigest()[:16]
                    for ref in refs
                ]
    notification = {"status": "unknown", "as_of": None}
    if include_probe:
        try:
            notification = pipeline_status(
                settings, instance.deployment_id, instance.metadata.get("notifications")
            )
        except READ_ERRORS as exc:
            notification["configuration_error"] = (
                "投递状态不可读（" + type(exc).__name__ + "）"
            )
    return state | {
        "notification": notification,
        "execution_gate": gate,
        "health": health
        | {
            "active_issues": issues,
            "status": "degraded"
            if issues and health["status"] == "ok"
            else health["status"],
            "checked_codes": sorted(checked),
            "observation_readable": observed,
        },
    }
