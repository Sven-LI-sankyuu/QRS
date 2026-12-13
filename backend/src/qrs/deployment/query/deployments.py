"""统一部署目录与策略关联列表，复用状态和版本化账户事实。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from qrs.config import Settings
from qrs.deployment.controls.controls import READ_ERRORS
from qrs.deployment.definition.summary import DeploymentSummary
from qrs.deployment.observation.account_summary import ACCOUNT_SUMMARY_SCHEMA

from .deployment_history import DeploymentHistoryQuery


class DeploymentQuery:
    """同一读者共享历史缓存，列表只返回状态、身份和账户摘要。"""

    def __init__(self, settings: Settings, benchmarks: Callable | None = None) -> None:
        """构造持久查询对象，不建立券商连接或改写登记。"""
        self.settings = settings
        self.history = DeploymentHistoryQuery(settings, benchmarks)

    def summaries(
        self,
        environment: str | None = None,
        strategy_id: str | None = None,
        allowed: set[str] | None = None,
        *,
        errors: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """按环境与策略过滤，多账户独立部署保留各自事实版本。"""
        if environment not in {None, "paper", "live"}:
            raise ValueError("部署环境必须为 paper 或 live")
        result = []
        registry = self.history.registry
        for identity in registry.identities() if allowed is None else sorted(allowed):
            try:
                instance = registry.get(identity)
                if environment and instance.environment != environment:
                    continue
                if strategy_id and instance.strategy_id != strategy_id:
                    continue
                definition = DeploymentSummary.from_deployment(instance)
                state = self.status(instance.deployment_id)
            except READ_ERRORS as exc:
                if errors is None:
                    raise
                errors["部署/" + identity] = (
                    "登记或控制状态不可读（" + type(exc).__name__ + "）"
                )
                continue
            account = {
                "latest_equity": None,
                "initial_equity": None,
                "change_percent": None,
                "return_verified": False,
                "return_as_of": None,
                "return_session_date": None,
                "return_status": "unavailable",
                "latest_fact_at": None,
            }
            if state["revision"]:
                try:
                    published = self.history.published(
                        instance.deployment_id, state["revision"]
                    )
                    performance = published.get("account_summary")
                    if (
                        not isinstance(performance, dict)
                        or not {"equity", "initial_equity", "as_of"}
                        <= performance.keys()
                        or not isinstance(performance["as_of"], str)
                        or performance.get("schema_version") != ACCOUNT_SUMMARY_SCHEMA
                    ):
                        raise ValueError("账户摘要尚未由观察写者发布，请核查观察服务")
                    bounded = self.history.registry.bounded(instance.deployment_id)
                    if (
                        bounded.end_exclusive
                        and datetime.fromisoformat(performance["as_of"])
                        >= bounded.end_exclusive
                    ):
                        raise ValueError("账户摘要超过部署结束边界，请核查观察发布")
                    account.update(
                        {
                            "latest_equity": performance["equity"],
                            "initial_equity": performance["initial_equity"],
                            "latest_fact_at": performance["as_of"],
                        }
                    )
                    returns = self.history.returns_summary(bounded, published)
                    account.update(
                        {
                            key: returns[key]
                            for key in (
                                "change_percent",
                                "return_verified",
                                "return_as_of",
                                "return_session_date",
                                "return_status",
                            )
                        }
                    )
                except READ_ERRORS as exc:
                    state["health"]["warnings"].append(
                        "账户摘要不可用（" + type(exc).__name__ + "）"
                    )
                    state["summary_error"] = state["health"]["warnings"][-1]
            result.append(
                definition.model_dump(mode="json")
                | account
                | {
                    "deployment_id": instance.deployment_id,
                    "strategy_name": state["strategy_name"],
                    "published": bool(state["revision"]),
                    "lifecycle": state["lifecycle"],
                    "status": state,
                    "started_at": instance.started_at.isoformat(),
                    "currency": instance.currency,
                }
            )
        return result

    def releases(self, deployment_id: str) -> list[dict[str, Any]]:
        """按冻结时间列出实际发布的身份、来源和执行权限。"""
        return self.history.registry.releases(deployment_id)

    def status(self, deployment_id: str) -> dict[str, Any]:
        """无观察的新部署返回明确待发布状态，已有观察继续严格核验。"""
        return self.history.status(deployment_id)
