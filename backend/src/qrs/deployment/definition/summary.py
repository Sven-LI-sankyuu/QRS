"""从部署登记构造公开的身份、运行环境及账户摘要。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.deployment.definition.deployment_registry import Deployment


class DeploymentSummary(BaseModel):
    """环境与执行端正交，比赛信息归入可选元数据。"""

    model_config = ConfigDict(extra="forbid")
    deployment_id: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    name: str
    strategy_id: str | None
    environment: Literal["paper", "live"]
    venue_kind: Literal["broker", "local_sim"] = "broker"
    broker_kind: Literal["paper_sim", "alpaca", "mt5", "ibkr"] | None = None
    shadow_of: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_experiment_id: str | None = None
    account: dict[str, Any]

    @model_validator(mode="after")
    def supported_venue(self) -> DeploymentSummary:
        """校验账户环境、执行端和部署对照关系。"""
        if self.venue_kind == "local_sim" and (
            self.broker_kind != "paper_sim" or self.environment != "paper"
        ):
            raise ValueError("本地模拟部署必须绑定模拟券商账户")
        if self.shadow_of == self.deployment_id:
            raise ValueError("对照部署不能引用自身")
        return self

    @classmethod
    def from_deployment(cls, instance: Deployment) -> DeploymentSummary:
        """从登记信息生成只读摘要。"""
        account = instance.model_dump(
            mode="json",
            exclude={
                "deployment_id",
                "name",
                "strategy_id",
                "environment",
                "competition_ref",
                "metadata",
                "source_experiment_id",
            },
        )
        return cls(
            deployment_id=instance.deployment_id,
            venue_kind="local_sim"
            if instance.metadata.get("broker_kind") == "paper_sim"
            else "broker",
            name=instance.name,
            strategy_id=instance.strategy_id,
            environment=instance.environment,
            broker_kind=instance.metadata.get("broker_kind"),
            account=account,
            source_experiment_id=instance.source_experiment_id,
            metadata=instance.metadata
            | (
                {"competition_ref": instance.competition_ref}
                if instance.competition_ref
                else {}
            ),
        )
