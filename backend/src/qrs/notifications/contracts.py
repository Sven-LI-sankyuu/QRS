"""定义不可变通知事实、声明式路由和渠道发送结果，不依赖业务实现。"""

from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Environment = Literal["paper", "live", "platform"]
Category = Literal["health_alert", "order", "periodic_report", "market_watch", "custom"]
Severity = Literal["info", "warning", "error"]
Source = Literal["deployment", "market_watch", "data", "service", "custom"]
AlertTier = Literal["L0", "L1", "L2", "L3"]


class NotificationPayload(BaseModel):
    """保存可被任意渠道渲染的摘要、指标、表格和具名图表。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    summary: str = ""
    metrics: list[dict[str, Any]] = Field(default_factory=list)
    tables: list[dict[str, Any]] = Field(default_factory=list)
    charts: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class NotificationEvent(BaseModel):
    """冻结一项已发生事实；身份、去重键和时区在入库前核对。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    event_id: str = Field(min_length=1, max_length=160)
    deployment_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+$")
    environment: Environment
    category: Category
    severity: Severity
    alert_tier: AlertTier | None = None
    title: str = Field(min_length=1, max_length=300)
    dedupe_key: str = Field(min_length=1, max_length=500)
    created_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    details_url: str | None = None
    payload: NotificationPayload

    @property
    def source(self) -> Source:
        """由冻结身份确定来源，标题、语言与级别不参与路由。"""
        if self.deployment_id:
            return "deployment"
        if self.category == "market_watch":
            return "market_watch"
        if self.category == "health_alert":
            return "data" if self.payload.metadata.get("pipeline_id") else "service"
        return "custom"

    @model_validator(mode="after")
    def valid_identity(self) -> "NotificationEvent":
        """平台事件与账户事件分别持有明确身份，过期时间晚于发生时间。"""
        if not self.title.strip() or not self.dedupe_key.strip():
            raise ValueError("通知标题与去重键不能仅含空白")
        if (self.environment == "platform") != (self.deployment_id is None):
            raise ValueError("平台事件不绑定部署，账户事件必须绑定部署")
        if self.expires_at is not None and self.expires_at <= self.created_at:
            raise ValueError("通知过期时刻必须晚于发生时刻")
        if self.alert_tier is None:
            inactive = self.payload.metadata.get("lifecycle") in {
                "paused",
                "ended",
            } and not self.payload.metadata.get("account_responsibility")
            tier = (
                "L3"
                if inactive
                else "L0"
                if self.environment == "live"
                and (
                    self.severity == "error"
                    or (
                        self.category == "health_alert"
                        and self.payload.metadata.get("subtype") == "recovery"
                    )
                )
                else "L1"
                if self.category in {"order", "periodic_report"}
                else "L2"
            )
            object.__setattr__(self, "alert_tier", tier)
        return self


class ChannelConfig(BaseModel):
    """只登记渠道能力和凭据环境变量名，配置中不保存秘密。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    channel_id: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    adapter: Literal["feishu_webhook", "webhook"]
    webhook_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    secret_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    minimum_send_interval: float = Field(default=1, ge=0, le=3600)


class RouteRule(BaseModel):
    """按事实字段匹配渠道；单部署规则优先覆盖环境默认规则。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source: Source | list[Source] | None = None
    environment: Environment | list[Environment] | None = None
    deployment_id: str | list[str] | None = None
    category: Category | list[Category] | None = None
    severity: Severity | list[Severity] | None = None
    alert_tier: AlertTier | list[AlertTier] | None = None
    channel_ids: list[str] = Field(min_length=1)
    silent_when_paused: bool = True

    @model_validator(mode="after")
    def validate_selectors(self):
        """空条件或重复目标均要求配置者澄清。"""
        if any(v == [] or v == "" for v in self.model_dump().values()) or len(
            set(self.channel_ids)
        ) != len(self.channel_ids):
            raise ValueError("通知规则存在空选择条件或重复目标")
        return self


class SendResult(BaseModel):
    """区分成功、确定可重试、确定拒绝与结果未知。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    state: Literal["sent", "retryable_error", "permanent_error", "unknown_timeout"]
    external_message_id: str | None = None
    error: str | None = None


class ChannelAdapter(Protocol):
    """渠道只消费已冻结事件，不读取部署或仲裁业务状态。"""

    def send(self, event: NotificationEvent) -> SendResult:
        """完成一次有界物理投递并如实报告已知结果。"""
        ...


def timestamp(value: datetime | None = None) -> str:
    """统一UTC存储格式，保证时间索引按字典顺序正确比较。"""
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat()
