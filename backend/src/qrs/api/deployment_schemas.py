"""定义部署目录、状态和访问能力的公开读取合同，供 OpenAPI 生成前端类型。"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from qrs.api.queries.overview_models import OverviewAlert
from qrs.brokers.risk.limits import AccountRiskLimits
from qrs.brokers.risk.stop import KillSwitchState
from qrs.deployment.definition.summary import DeploymentSummary
from qrs.preferences import MarketColorConvention


class AffectedDeployment(BaseModel):
    """列明同账户受停单影响的部署。"""

    deployment_id: str
    name: str


class AccountControl(BaseModel):
    """账户停单与运行器下单权限分别表达。"""

    account_digest: str
    environment: str
    affected_deployments: list[AffectedDeployment]
    limits_release: str | None
    risk_limits: AccountRiskLimits | None
    history: list[KillSwitchState]
    kill_switch: KillSwitchState
    scope: Literal["account"]
    action: Literal["stop_new_orders"]


class RuntimeConfig(BaseModel):
    """按当前入口声明访问权限，浏览器不自行推导权限。"""

    access_mode: Literal["workspace", "public_readonly"]
    allow_review: bool
    allow_writes: bool
    login_required: bool
    login_path: str | None
    market_color_convention: MarketColorConvention


class DeploymentIssue(BaseModel):
    """保留统一问题身份及来源扩展证据。"""

    model_config = ConfigDict(extra="allow")
    source: str
    code: str
    message: str
    pending_count: int | None = None
    observed_at: str | None = None
    recovery_phase: str | None = None


class GateReason(BaseModel):
    """保存阻断订单的明确业务原因。"""

    code: str
    message: str


class ExecutionGate(BaseModel):
    """执行门禁与健康分别投影。"""

    state: Literal["armed", "disarmed", "blocked"]
    block_reasons: list[GateReason]


class DeploymentHealth(BaseModel):
    """保存当前问题、独立警告与观察时刻。"""

    status: Literal["ok", "degraded", "stale", "offline"]
    active_issues: list[DeploymentIssue]
    observer_updated_at: str | None
    warnings: list[str]


class ExtensionField(BaseModel):
    """以名称和值表达部署适配器提供的事实。"""

    key: str | None = None
    status: str | None = None
    label: str
    value: Any


class DeploymentExtension(BaseModel):
    """保存一个命名事实分区。"""

    key: str
    title: str
    fields: list[ExtensionField]


class NotificationStatus(BaseModel):
    """保存通知管道的独立状态。"""

    status: str
    as_of: str | None
    enabled: bool = False
    source: dict[str, Any] | None = None
    sender: dict[str, Any] | None = None
    current_counts: dict[str, int] = Field(default_factory=dict)
    historical_counts: dict[str, int] = Field(default_factory=dict)
    disposition_counts: dict[str, int] = Field(default_factory=dict)
    configuration_error: str | None = None


class DeploymentCapabilities(BaseModel):
    """声明当前部署是否具备候选观察内容。"""

    candidates: bool
    strategy_detail: bool = True
    public_sections: list[Literal["observation", "performance", "releases"]] | None = (
        None
    )


class ReadinessCheck(BaseModel):
    """本地核验的归属、时刻和原始证据。"""

    owner: Literal["data", "strategy", "operations", "account"]
    name: str
    state: Literal[
        "missing",
        "pending",
        "failed",
        "verified",
        "unknown",
        "mismatch",
        "expired",
        "blocked",
        "stale",
    ]
    at: str | None = None
    evidence: str | None = None
    version: str | None = None
    start: str | None = None
    advisory: bool = False
    first_at: str | None = None
    recovered_at: str | None = None
    valid_until: str | None = None
    deadline: str | None = None
    next_check: str | None = None


class SessionReadiness(BaseModel):
    """时间和检查结果仅供展示。"""

    phase: Literal[
        "preparing", "entry", "outside", "rest", "closed", "unscheduled", "unknown"
    ]
    as_of: str | None = None
    session: str | None = None
    deadline: str | None = None
    entry_start: str | None = None
    entry_end: str | None = None
    expires_at: str | None = None
    submitted_at: str | None = None
    checks: list[ReadinessCheck]


class DeploymentStatus(BaseModel):
    """高频状态只返回身份、权限、健康及内容版本，不携带历史明细。"""

    strategy_name: str
    deployment_id: str
    name: str
    strategy_id: str | None
    environment: str
    observation_source: Literal["execution", "statement", "broker"]
    lifecycle: Literal["active", "paused", "ended"]
    execution_gate: ExecutionGate
    health: DeploymentHealth
    readiness: SessionReadiness | None = None
    revision: int
    data_revision: str
    view_revision: str
    generated_at: str
    as_of: str | None
    extensions: list[DeploymentExtension]
    alerts: list[OverviewAlert] = []
    notification: NotificationStatus
    capabilities: DeploymentCapabilities


class DeploymentDirectoryEntry(DeploymentSummary):
    """在同一部署身份上增加目录所需的轻量实际账户摘要。"""

    deployment_id: str
    strategy_name: str
    lifecycle: Literal["active", "paused", "ended"]
    published: bool
    status: DeploymentStatus
    latest_equity: float | None
    initial_equity: float | None
    change_percent: float | None
    return_verified: bool
    latest_fact_at: str | None
    return_as_of: str | None = None
    return_session_date: str | None = None
    return_status: Literal["verified", "partial", "unavailable"] = "unavailable"
    started_at: str
    currency: str
