"""读取单一部署清单，按声明装配券商及可选终端。"""

import re
import sys
from pathlib import Path
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from qrs.brokers.configuration import BrokerConfiguration
from qrs.brokers.risk.limits import AccountRiskLimits
from qrs.config import Settings
from qrs.deployment.controls.execution_policy import ExecutionPolicy
from qrs.deployment.runtime.mt5_service import (
    mt5_service_spec,
)
from qrs.io import read_yaml
from qrs.ops.contracts import HealthCheckSpec, RestartPolicy, ServiceSpec

from .deployments import DailyRestartWindow


class ManifestObservation(BaseModel):
    """统一声明观察频率及访问范围，访问范围仅由当前清单授予。"""

    model_config = ConfigDict(extra="forbid")
    public: bool = False
    poll_seconds: float = Field(default=5, ge=1, le=60)
    statement_start: AwareDatetime | None = Field(
        default=None,
        description="本会话显式读取执行流水的起点；比赛账户期初和已归档历史保持独立。",
    )


class DeploymentManifest(BaseModel):
    """一个清单对应一个稳定部署及已冻结 Release 身份。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal["1.0"] = "1.0"
    deployment_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    strategy_id: str | None = Field(default=None, min_length=1)
    release_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    reference_run_id: str | None = Field(default=None, min_length=1)
    reference_differences: dict[str, str] = Field(default_factory=dict)
    fixed_replay_run_id: str | None = Field(default=None, min_length=1)
    deployment_hook: str | None = Field(default=None, min_length=1)
    strategy_parameters: dict[str, Any] = Field(default_factory=dict)
    native_model_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    symbols: tuple[str, ...] = ()
    environment: Literal["paper", "live"] = "paper"
    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    broker: BrokerConfiguration
    execution_policy: ExecutionPolicy = Field(default_factory=ExecutionPolicy)
    risk_limits: AccountRiskLimits
    observation_only: bool = True
    observation: ManifestObservation = Field(default_factory=ManifestObservation)
    daily_restart_window: DailyRestartWindow | None = None

    @model_validator(mode="after")
    def valid_environment(self):
        """模拟券商不能冒充实盘，特殊路径标识直接拒绝。"""
        if (
            self.broker.kind == "binance"
            and self.environment == "live"
            and (
                not self.observation_only
                or self.execution_policy.allow_order_submission
            )
        ):
            raise ValueError("Binance 实盘只允许关闭发送的观察部署")
        policy = self.execution_policy
        if policy.protection_recheck_seconds and (
            not policy.cycle_sessions
            or self.environment != "paper"
            or self.broker.kind != "ibkr"
            or self.risk_limits.paper_stop_mark_window
        ):
            raise ValueError("止损过期重核要求明确周期、盈透模拟和新鲜双边报价")
        if policy.cycle_sessions:
            from qrs.deployment.controls.session_inputs import validate_cycle

            validate_cycle(self)
        if policy.session_scoped and (
            self.environment != "paper"
            or (
                self.broker.kind != "paper_sim"
                and not (self.broker.kind == "ibkr" and policy.cycle_sessions)
            )
            or self.observation_only
            or self.fixed_replay_run_id
            or not (
                self.execution_policy.allow_order_submission or self.deployment_hook
            )
            or not self.execution_policy.require_human_arm
            or self.execution_policy.authorization_expires_at is None
        ):
            raise ValueError("按时段运行要求有界的模拟发布和兼容的账户入口")
        if self.reference_run_id and self.fixed_replay_run_id:
            raise ValueError("参考回测与固定回放只能选择一种用途")
        if self.reference_differences and (
            not (self.reference_run_id or self.fixed_replay_run_id)
            or any(not v.strip() for v in self.reference_differences.values())
        ):
            raise ValueError("声明差异需要选中运行并说明影响")
        if self.fixed_replay_run_id and (
            self.environment != "paper"
            or self.broker.kind != "paper_sim"
            or self.deployment_hook
            or self.observation_only
        ):
            raise ValueError("固定同源回放只允许本地模拟的显式事件流")
        if self.strategy_id is None and (
            not self.observation_only
            or self.execution_policy.allow_order_submission
            or self.deployment_hook
            or self.strategy_parameters
        ):
            raise ValueError(
                "纯观察任务只读取账户或行情，不接受策略参数、执行钩子与下单权限"
            )
        if self.native_model_sha256 and (
            not self.strategy_id or self.broker.kind != "mt5"
        ):
            raise ValueError("MT5 原生模型需要已登记的策略和终端")
        if self.deployment_id in {".", ".."}:
            raise ValueError("部署身份无效")
        self.broker.validate_environment(self.environment)
        if not self.observation_only:
            self.risk_limits.require_payment_support(self.broker)
        return self

    def create_broker(self, settings: Settings, **injected):
        """只在建立会话时读取秘密；测试和既有行情可显式注入回调。"""
        self.validate_strategy(settings)
        return self.broker.open(
            settings,
            self.environment,
            self.execution_policy.allow_order_submission and not self.observation_only,
            **injected,
        )

    def validate_strategy(self, settings: Settings) -> None:
        """在创建资源或连接前核验正式归属与观察占位策略的执行限制。"""
        from qrs.strategy.definition.registry import strategy_descriptor

        if self.strategy_id is None:
            if self.environment == "live":
                raise ValueError("实盘部署必须关联正式登记的策略")
            return
        definition, _ = strategy_descriptor(self.strategy_id, settings)
        if not definition.compatibility.modes and (
            not self.observation_only
            or self.execution_policy.allow_order_submission
            or self.deployment_hook
        ):
            raise ValueError("观察占位策略未开放执行模式，只允许关闭下单的只读观察")


def frozen_manifest(manifest, settings):
    """把工作区内的模拟账本或账户报表目录固定为可迁移的工作区引用。"""
    content = manifest.model_dump(mode="json")
    for key in ("require_currency_cash", "require_settled_cash", "payment_fee_buffer"):
        if not content["risk_limits"][key]:
            del content["risk_limits"][key]
    if not content["risk_limits"]["quote_currency_order_caps"]:
        del content["risk_limits"]["quote_currency_order_caps"]
    if not content["reference_run_id"]:
        del content["reference_run_id"]
    if not content["reference_differences"]:
        del content["reference_differences"]
    if content["fixed_replay_run_id"] is None:
        del content["fixed_replay_run_id"]
    if content["native_model_sha256"] is None:
        del content["native_model_sha256"]
    parameters = content["broker"]["parameters"]
    resource = {"paper_sim": "database", "ibkr": "execution_reports"}.get(
        manifest.broker.kind
    )
    if settings.workspace_root and resource and parameters.get(resource):
        path = Path(parameters[resource]).resolve()
        if path.is_relative_to(settings.workspace_root):
            parameters[resource] = (
                "workspace:" + path.relative_to(settings.workspace_root).as_posix()
            )
    return content


def load_deployment_manifest(path: Path | str) -> DeploymentManifest:
    """相对文件路径统一相对于清单，不依赖启动目录。"""
    path = Path(path).expanduser().resolve()
    raw = read_yaml(path)
    parameters = raw.get("broker", {}).get("parameters", {})
    resource = {"paper_sim": "database", "ibkr": "execution_reports"}.get(
        raw.get("broker", {}).get("kind")
    )
    location = parameters.get(resource)
    if isinstance(location, str) and location.startswith("workspace:"):
        from qrs.config import get_settings

        root = get_settings().workspace_root
        relative = Path(location.removeprefix("workspace:"))
        if (
            root is None
            or relative.is_absolute()
            or ".." in relative.parts
            or not relative.parts
        ):
            raise ValueError("冻结账户资源需要有效的工作区相对路径")
        parameters[resource] = str(root / relative)
    manifest = DeploymentManifest.model_validate(raw)
    return manifest.model_copy(
        update={"broker": manifest.broker.resolve_paths(path.parent)}
    )


def find_deployment_manifest(settings: Settings, deployment_id: str) -> Path:
    """从正式部署元数据或固定配置目录定位唯一清单，拒绝模糊来源。"""
    from .deployment_registry import Deployments

    deployment = Deployments(settings).get(deployment_id)
    declared = deployment.metadata.get("broker_manifest")
    if declared:
        path = Path(declared).expanduser()
        if not path.is_absolute():
            if not settings.workspace_root or ".." in path.parts:
                raise ValueError("相对部署清单需要明确工作区")
            path = settings.workspace_root / path
        path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError("登记的部署清单不存在")
        return path
    root = (settings.workspace_root or settings.config_root) / "deployments"
    candidates = [
        path
        for path in (
            root / deployment_id / "deployment.yaml",
            root / f"{deployment_id}.yaml",
        )
        if path.is_file()
    ]
    if len(candidates) != 1:
        raise ValueError("需要通过 --manifest 指定唯一部署清单")
    return candidates[0]


def manifest_services(paths: list[Path], settings: Settings):
    """仅生成明确登记清单的 MT5 服务，冲突在加载时拒绝。"""
    specs, prefixes, ports, displays, identities, accounts = (
        [],
        set(),
        set(),
        set(),
        set(),
        set(),
    )
    for path in paths:
        manifest = load_deployment_manifest(path)
        if manifest.deployment_id in identities:
            raise ValueError("部署清单身份重复")
        identities.add(manifest.deployment_id)
        config = manifest.broker.headless
        if config:
            key = (config.expected_server, manifest.environment, config.login)
            if (
                config.wine_prefix in prefixes
                or config.bridge_port in ports
                or config.display in displays
                or key in accounts
            ):
                raise ValueError("MT5 前缀、端口、显示或账户身份重复")
            prefixes.add(config.wine_prefix)
            ports.add(config.bridge_port)
            displays.add(config.display)
            accounts.add(key)
            specs.append(
                mt5_service_spec(
                    manifest.deployment_id,
                    path.resolve(),
                    config,
                    settings.backend_root,
                )
            )
        identity = re.sub("[^a-z0-9_]", "_", manifest.deployment_id.lower())
        command = [sys.executable, "-m", "qrs.cli.app"]
        specs.append(
            ServiceSpec(
                service_id=f"deployment_runtime_{identity}",
                display_name=f"券商账户观察 {manifest.deployment_id}",
                deployment_id=manifest.deployment_id,
                tier="trading_stateful",
                command=[*command, "deployment", "observe-broker", str(path.resolve())],
                cwd=str(settings.backend_root),
                env_file=str(config.env_file) if config else None,
                healthcheck=HealthCheckSpec(type="process"),
                restart_policy=RestartPolicy(
                    mode="never_auto_restart_armed",
                    disarm_command=[
                        *command,
                        "deployment",
                        "halt",
                        manifest.deployment_id,
                        "--reason",
                        "ops_broker_restart",
                    ],
                ),
            )
        )
    return specs
