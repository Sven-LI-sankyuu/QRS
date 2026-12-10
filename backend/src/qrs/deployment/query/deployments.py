"""统一部署目录与策略关联列表，复用状态和版本化账户事实。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment
from qrs.deployment.definition.summary import DeploymentSummary
from qrs.deployment.observation.account_summary import ACCOUNT_SUMMARY_SCHEMA
from qrs.strategy.definition.registry import strategy_read_descriptor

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
    ) -> list[dict[str, Any]]:
        """按环境与策略过滤，多账户独立部署保留各自事实版本。"""
        if environment not in {None, "paper", "live"}:
            raise ValueError("部署环境必须为 paper 或 live")
        result = []
        for row in self.history.list_deployments(allowed):
            if environment and row["environment"] != environment:
                continue
            if strategy_id and row["strategy_id"] != strategy_id:
                continue
            instance = Deployment.model_validate(
                {
                    key: value
                    for key, value in row.items()
                    if key in Deployment.model_fields
                }
            )
            definition = DeploymentSummary.from_deployment(instance)
            if row["published"]:
                state = self.history.status(instance.deployment_id)
                published = self.history.published(
                    instance.deployment_id, state["revision"]
                )
                performance = published.get("account_summary")
                if (
                    performance is None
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
                account = {
                    "latest_equity": performance["equity"],
                    "initial_equity": performance["initial_equity"],
                    "latest_fact_at": performance["as_of"],
                }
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
            else:
                state = self._unpublished(instance, row["lifecycle"])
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
            result.append(
                definition.model_dump(mode="json")
                | account
                | {
                    "deployment_id": instance.deployment_id,
                    "strategy_name": state["strategy_name"],
                    "published": row["published"],
                    "lifecycle": state["lifecycle"],
                    "status": self._with_control(state, instance),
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
        instance = self.history.registry.get(deployment_id)
        if (self.history.root / deployment_id / "latest.json").is_file():
            return self._with_control(self.history.status(deployment_id), instance)
        return self._with_control(
            self._unpublished(
                instance, self.history.registry.control(deployment_id)["state"]
            ),
            instance,
        )

    def _with_control(self, state: dict, instance: Deployment) -> dict:
        """账户停单直接投影到门禁，观察缓存不能覆盖持久锁。"""
        from qrs.deployment.controls.controls import read_account_state

        control = read_account_state(self.settings, instance)
        if control.state != "halted":
            return state
        return state | {
            "execution_gate": {
                "state": "blocked",
                "block_reasons": [
                    *state["execution_gate"]["block_reasons"],
                    {
                        "code": "account_halted",
                        "message": control.reason,
                    },
                ],
            }
        }

    def _unpublished(self, instance: Deployment, lifecycle: str) -> dict[str, Any]:
        """新登记明确显示缺观察事实，资金和收益保持空值。"""
        control = self.history.registry.control(instance.deployment_id)
        return {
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
            "lifecycle": lifecycle,
            "execution_gate": {
                "state": "blocked" if lifecycle == "active" else "disarmed",
                "block_reasons": [
                    {"code": "unpublished", "message": "尚无已核验观察事实"}
                ],
            },
            "health": {
                "status": "offline",
                "active_issues": [
                    {
                        "source": "observer",
                        "code": "unpublished",
                        "message": "观察尚未发布",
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
