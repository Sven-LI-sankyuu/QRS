"""管理用户显式创建的 Deployment、生命周期和不可变执行归属。

登记与控制事件独立于冻结 Run。旧 Run 通过外部关联保留原文，所有写入在独占锁
内原子提交；读取者仅取得已提交版本，不需要券商连接。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from string import ascii_letters, digits
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.config import Settings
from qrs.io import read_json
from qrs.storage.atomic import atomic_json, utc_now
from qrs.storage.locking import exclusive_lock

IDENTITY_CHARS = ascii_letters + digits + "_.-"


class Deployment(BaseModel):
    """定义一个账户上持续执行指定策略的用户安排。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal["1.0"] = "1.0"
    deployment_id: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    name: str = Field(min_length=1)
    strategy_id: str | None = Field(default=None, min_length=1)
    environment: Literal["paper", "live"]
    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    connection_profile_id: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", max_length=80
    )
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime
    end_exclusive: datetime | None = None
    calendar: str = "XNYS"
    timezone: str = "America/New_York"
    currency: str = Field(pattern=r"^(?:[A-Z]{3}|USDT)$")
    baseline_at: datetime
    competition_ref: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_experiment_id: str | None = None
    capital_basis: Literal["account_equity"] = "account_equity"
    cash_flow_coverage: Literal["unknown", "verified_no_external_flows"] = "unknown"
    notification_audiences: list[str] = Field(
        default_factory=list, max_length=0, exclude=True
    )

    @model_validator(mode="after")
    def valid_times(self) -> Deployment:
        """业务期间和期初快照分别保存，所有时刻要求明确时区。"""
        for value in (
            self.created_at,
            self.started_at,
            self.baseline_at,
            self.end_exclusive,
        ):
            if value is not None and value.tzinfo is None:
                raise ValueError("Deployment 的时间必须包含时区")
        if self.baseline_at > self.started_at:
            raise ValueError("期初快照时刻不能迟于业务起点")
        if self.end_exclusive is not None and self.end_exclusive <= self.started_at:
            raise ValueError("结束边界必须晚于开始时间")
        ZoneInfo(self.timezone)
        return self


class Deployments:
    """在账户之外保存稳定业务身份，禁止静默创建和重复归属。"""

    def __init__(self, settings: Settings) -> None:
        """绑定工作区唯一登记目录。"""
        self.settings = settings
        self.root = settings.storage_root / "deployments"

    def directory(self, deployment_id: str) -> Path:
        """校验标识后定位登记，拒绝路径参数。"""
        if (
            not deployment_id
            or any(c not in IDENTITY_CHARS for c in deployment_id)
            or deployment_id in {".", ".."}
        ):
            raise ValueError("Deployment 标识无效")
        return self.root / deployment_id

    def get(self, deployment_id: str) -> Deployment:
        """严格读取用户创建的登记。"""
        path = self.directory(deployment_id) / "deployment.json"
        if not path.exists():
            raise KeyError("Deployment 不存在")
        instance = Deployment.model_validate(read_json(path))
        if instance.environment == "live" and instance.strategy_id is None:
            raise ValueError("存量实盘缺少策略归属，请用 deployment bind-strategy 补绑")
        return instance

    def all(self) -> list[Deployment]:
        """只列出明确登记过的实例。"""
        return [self.get(identity) for identity in self.identities()]

    def identities(self) -> list[str]:
        """先枚举登记身份，批量只读和巡检可逐项隔离损坏记录。"""
        return [p.parent.name for p in sorted(self.root.glob("*/deployment.json"))]

    def control_lock(self, deployment_id: str):
        """同一部署的控制写入与交接互斥，跨部署登记查重仍由目录锁负责。"""
        directory = self.directory(deployment_id)
        if not (directory / "deployment.json").is_file():
            raise KeyError("Deployment 不存在")
        return exclusive_lock(directory / "control.lock")

    def create(self, instance: Deployment) -> Deployment:
        """原子创建独立实例，初始暂停，历史关联不授予交易权限。"""
        from qrs.strategy.definition.registry import strategy_descriptor

        if instance.source_experiment_id is not None:
            from qrs.experiment.definition.index import Registry

            source = Registry(self.settings).get_experiment(
                instance.source_experiment_id
            )
            if source["strategy_id"] != instance.strategy_id:
                raise ValueError("来源实验与部署所属策略不一致")
        with exclusive_lock(self.root / "registry.lock"):
            if instance.strategy_id is not None:
                strategy_descriptor(instance.strategy_id, self.settings)
            elif instance.environment == "live":
                raise ValueError("实盘部署必须关联正式登记的策略")
            elif instance.source_experiment_id is not None:
                raise ValueError("纯观察部署不绑定策略实验")
            directory = self.directory(instance.deployment_id)
            if (directory / "deployment.json").exists():
                raise ValueError("Deployment 已存在")
            for other in self.all():
                if (
                    other.account_digest == instance.account_digest
                    and self.control(other.deployment_id)["state"] != "ended"
                ):
                    raise ValueError(
                        "该账户已有未结束的 Deployment，账户资金不能重复归属"
                    )
            atomic_json(
                directory / "control.json",
                {
                    "revision": 1,
                    "state": "paused",
                    "updated_at": utc_now(),
                    "reason": "用户创建；补数据允许，订单关闭",
                },
            )
            atomic_json(
                directory / "lifecycle" / "00000000000000000001.json",
                read_json(directory / "control.json"),
            )
            atomic_json(directory / "deployment.json", instance.model_dump(mode="json"))
        return instance

    def bind_strategy(
        self,
        deployment_id: str,
        strategy_id: str,
        account_digest: str,
        registration: Path | None = None,
    ) -> dict[str, Any]:
        """为既有只读报表观察补绑正式策略，保留原登记和历史观察。"""
        from .strategy_binding import bind_strategy

        return bind_strategy(
            self, deployment_id, strategy_id, account_digest, registration
        )

    def controlled(self, deployment_id: str) -> tuple[Deployment, dict[str, Any]]:
        """每次核验各读一次正式登记与当前控制，下一次发送重新读取。"""
        instance = self.get(deployment_id)
        if instance.deployment_id != deployment_id:
            raise ValueError("登记与部署目录身份不符")
        return instance, read_json(self.directory(deployment_id) / "control.json")

    def control(self, deployment_id: str) -> dict[str, Any]:
        """读取用户意图，执行健康与订单授权单独核对。"""
        return self.controlled(deployment_id)[1]

    def bounded(self, deployment_id: str) -> Deployment:
        """结束事件确定实际业务边界，原始用户登记保持不可变。"""
        instance, control = self.controlled(deployment_id)
        if control["state"] == "ended":
            ended = datetime.fromisoformat(control["updated_at"])
            instance = instance.model_copy(
                update={
                    "end_exclusive": min(instance.end_exclusive, ended)
                    if instance.end_exclusive
                    else ended
                }
            )
        return instance

    def permits_submission(self, deployment_id: str, at: datetime) -> bool:
        """同时核对用户状态和业务时间边界，独立 ARM 仍由执行运行时检查。"""
        if at.tzinfo is None:
            raise ValueError("订单检查时刻必须包含时区")
        instance, control = self.controlled(deployment_id)
        return bool(
            control["state"] == "active"
            and at >= instance.started_at
            and (instance.end_exclusive is None or at < instance.end_exclusive)
        )

    def transition(
        self,
        deployment_id: str,
        state: Literal["active", "paused", "ended"],
        reason: str,
        *,
        paused_revision: int | None = None,
    ) -> dict[str, Any]:
        """记录显式生命周期操作，结束后保留历史且禁止重新启用。"""
        if not reason.strip():
            raise ValueError("生命周期操作需要说明原因")
        with self.control_lock(deployment_id):
            previous = self.control(deployment_id)
            if paused_revision is not None and (
                state != "active"
                or previous["state"] != "paused"
                or previous["revision"] != paused_revision
            ):
                raise PermissionError("暂停安排已变化，禁止沿用旧的接续请求")
            if previous["state"] == "ended":
                raise ValueError("已结束 Deployment 不能再次启动")
            value = {
                "revision": previous["revision"] + 1,
                "state": state,
                "reason": reason,
                "updated_at": utc_now(),
            }
            directory = self.directory(deployment_id)
            atomic_json(
                directory / "lifecycle" / f"{value['revision']:020d}.json", value
            )
            atomic_json(directory / "control.json", value)
        return value

    def releases(self, deployment_id: str) -> list[dict[str, Any]]:
        """列出当前部署原子登记的冻结发布，校验目录身份。"""
        self.get(deployment_id)
        result = []
        for path in (self.directory(deployment_id) / "releases").glob("*.json"):
            row = read_json(path)
            if (row["deployment_id"], row["release_id"]) != (deployment_id, path.stem):
                raise ValueError("发布收据与部署目录身份不符")
            result.append(row)
        return sorted(result, key=lambda row: (row["created_at"], row["release_id"]))
