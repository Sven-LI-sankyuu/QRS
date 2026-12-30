"""定义券商同步边界与严格事实模型；数量按券商单位，金额按账户币种。"""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from qrs.data.instruments.binance import BinanceInstrument


class WriteNotAttempted(PermissionError):
    """适配器已证明本请求没有进入原生写入。"""


class HistoryClockGap(ValueError):
    """桥接时钟未覆盖原查询，报告首段缺失范围，不移动原起点。"""

    def __init__(self, start, end, left, right):
        """只接受有效且确有缺口的带时区区间。"""
        if (
            any(t.utcoffset() is None for t in (start, end, left, right))
            or start >= end
            or left >= right
            or (left <= start and end <= right)
        ):
            raise ValueError("无效的历史时钟区间")
        self.verified = (left, right)
        self.gap = (start, min(end, left)) if start < left else (max(start, right), end)
        super().__init__(
            "unverified_server_clock_interval "
            f"[{self.gap[0].isoformat()}, {self.gap[1].isoformat()})"
        )


class QuoteUnavailable(ValueError):
    """订阅正在等待可用双边报价；调用方须保留缺口并等待下一次行情。"""

    def __init__(self, symbol: str, reason: str):
        """保存明确标的和等待原因，不把无效协议或身份错误归入等待。"""
        self.symbol, self.reason = symbol, reason
        super().__init__(f"{symbol} {reason}")


class BrokerModel(BaseModel):
    """拒绝未知字段、非有限数值及原地修改。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class BrokerCapabilities(BrokerModel):
    """声明实际已实现的订单和账户能力。"""

    order_types: tuple[Literal["market", "limit", "stop"], ...] = ("market", "limit")
    account_mode: Literal["netting", "hedging"] = "netting"
    statements: bool = True
    fractional: bool = False
    positions_scoped: bool = False
    order_modification: bool = False

    exit_types: tuple[Literal["market", "limit"], ...] = ("limit", "market")
    ticket_exit: bool = False
    atomic_reduce_only: bool = False

    def require_portfolio(self, template):
        """按所选原生模板核对全生命周期，包含成交后的保护和撤改。"""
        if self.ticket_exit and not getattr(template, "supports_ticket_exit", False):
            raise ValueError("整户范围核验后仍须声明按原票退出能力")
        required = set(getattr(template, "required_order_types", ("limit",)))
        missing = required.difference(self.order_types)
        if missing:
            raise ValueError(
                "所选券商与原生模板的订单能力不匹配：" + ", ".join(sorted(missing))
            )
        if not self.statements:
            raise ValueError("原生部署要求权威委托终态和逐笔成交查询")
        if (
            getattr(template, "requires_order_modification", False)
            and not self.order_modification
        ):
            raise ValueError("券商尚未实现策略必需的同票修改")
        if (
            getattr(template, "requires_atomic_reduce_only", False)
            and not self.atomic_reduce_only
        ):
            raise ValueError("缺少券商原子只减仓能力")
        choices = getattr(template, "execution_choices", None)
        if choices is None:
            choices = tuple(t for t in ("limit", "market") if t in required)
        for method in choices:
            if method in self.order_types and method in self.exit_types:
                return method
        if choices or self.ticket_exit:
            raise ValueError("策略缺少可用的入场和退出组合")


class BrokerCurrencyQuote(BrokerModel):
    """将标的计价币种折算为账户币种的可核验双边价格。"""

    base: str = Field(pattern=r"^[A-Z]{3}$")
    counter: str = Field(pattern=r"^[A-Z]{3}$")
    symbol: str = Field(min_length=1)
    bid: Decimal = Field(gt=0)
    ask: Decimal = Field(gt=0)
    observed_at: AwareDatetime

    @model_validator(mode="after")
    def check_market(self):
        """拒绝同币种或倒挂的换汇价格。"""
        if self.base == self.counter or self.bid > self.ask:
            raise ValueError("无效的换汇报价")
        return self


ArcaSegment = Literal["overnight", "early", "core", "late"]


class ArcaSession(BrokerModel):
    """一次仅对 NYSE Arca 指定交易日、时段和来源有效，限本地模拟与历史。"""

    trading_day: date
    segment: ArcaSegment
    venue: Literal["ARCX"]
    source: str = Field(min_length=1)

    @property
    def bounds(self):
        """交易所日历决定起止，调用方不能自定。"""
        from qrs.data.instruments.calendar import arca_bounds

        return arca_bounds(self.trading_day, self.segment)

    def contains(self, instant):
        """收盘一刻及之后不得新增成交。"""
        start, end = self.bounds
        return start <= instant < end

    def executable(self, quote, instant):
        """同时要求同场所首报、同源和仍可成交，不接续上一段陈价。"""
        return (
            quote.arca_session == self
            and self.contains(instant)
            and self.contains(quote.observed_at)
            and quote.observed_at <= instant
            and quote.trading_enabled is True
        )


class BrokerSymbolSpec(BrokerModel):
    """保存实时核验的交易单位、价格步长和账户模式。"""

    symbol: str = Field(min_length=1)
    contract_size: Decimal = Field(gt=0)
    volume_min: Decimal = Field(gt=0)
    volume_step: Decimal = Field(gt=0)
    price_tick: Decimal = Field(gt=0)
    currency: str = Field(pattern=r"^(?:[A-Z]{3}|USDT)$")
    binance: BinanceInstrument | None = None
    arca_segments: tuple[ArcaSegment, ...] = Field(
        default=(), exclude_if=lambda v: not v
    )
    arca_source: str | None = Field(
        default=None, min_length=1, exclude_if=lambda v: v is None
    )

    def native_quantity(self, units: Decimal, *, exact=True) -> Decimal:
        """按标的单位换算手数。固定目标必须精确，预算定仓允许向零取整。"""
        if not units.is_finite():
            raise ValueError("无效的目标数量")
        lots = (
            abs(units) // (self.contract_size * self.volume_step)
        ) * self.volume_step
        if lots < self.volume_min:
            lots = Decimal(0)
        if exact and lots * self.contract_size != abs(units):
            raise ValueError("目标数量不能由最小量、步长和乘数精确表达")
        return lots if units >= 0 else -lots

    @model_validator(mode="after")
    def check_arca(self):
        """市场能力、行情授权与专用交易资料必须一起冻结。"""
        if bool(self.arca_segments) != bool(self.arca_source) or (
            self.arca_segments
            and (
                self.binance
                or self.currency != "USD"
                or self.contract_size != 1
                or len(set(self.arca_segments)) != len(self.arca_segments)
            )
        ):
            raise ValueError("invalid_arca_spec")
        return self

    @model_validator(mode="after")
    def check_binance(self):
        """交易场所身份与步长、单位和计价币必须同源。"""
        rule = self.binance
        if rule is not None and (
            self.symbol,
            self.currency,
            self.price_tick,
            self.volume_step,
            self.volume_min,
            self.contract_size,
        ) != (
            rule.identity,
            rule.quote,
            rule.tick,
            rule.step,
            rule.minimum,
            rule.multiplier,
        ):
            raise ValueError("Binance 规格与券商单位不匹配")
        if self.symbol.startswith("BINANCE:") and not rule:
            raise ValueError("缺少 Binance 规格")
        return self

    @classmethod
    def from_binance(cls, rule):
        """从同一份规则构造历史与模拟使用的交易单位。"""
        return cls(
            symbol=rule.identity,
            currency=rule.quote,
            price_tick=rule.tick,
            volume_step=rule.step,
            volume_min=rule.minimum,
            contract_size=rule.multiplier,
            binance=rule,
        )

    account_mode: Literal["netting", "hedging"] = "netting"
    initial_margin_rate: Decimal | None = Field(default=None, gt=0, le=1)
    maintenance_margin_rate: Decimal | None = Field(default=None, gt=0, le=1)
    filling_modes: tuple[int, ...] = ()
    volume_unit: Literal["unit", "lot"] = "unit"


class BrokerQuote(BrokerModel):
    """带真实观察时间的双边报价和可选本次可成交数量。"""

    symbol: str = Field(min_length=1)
    bid: Decimal = Field(gt=0)
    ask: Decimal = Field(gt=0)
    observed_at: AwareDatetime
    available_volume: Decimal | None = Field(default=None, ge=0)
    arca_session: ArcaSession | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    trading_enabled: bool | None = Field(
        default=None, strict=True, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def valid_spread(self):
        """拒绝倒挂报价。"""
        if self.bid > self.ask:
            raise ValueError("买价不能高于卖价")
        return self


class BrokerAccountSnapshot(BrokerModel):
    """账户级权威资金快照。"""

    account_id: str
    currency: str
    cash: Decimal
    cash_by_currency: dict[str, Decimal] | None = None
    settled_by_currency: dict[str, Decimal] | None = None
    equity: Decimal
    available_funds: Decimal
    observed_at: AwareDatetime
    account_mode: Literal["netting", "hedging"] = "netting"


class BrokerPosition(BrokerModel):
    """数量带方向；可选账户估值与可交易报价分别记录。"""

    position_id: str
    symbol: str
    quantity: Decimal
    average_price: Decimal | None = Field(ge=0)
    unrealized_pnl: Decimal | None = None
    market_price: Decimal | None = Field(default=None, gt=0)
    market_value: Decimal | None = None
    valuation_currency: str | None = None
    valuation_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def complete_valuation(self):
        """账户估值四项同时提供，缺失保持未知并拒绝部分字段。"""
        fields = (
            self.market_price,
            self.market_value,
            self.valuation_currency,
            self.valuation_at,
        )
        if any(value is not None for value in fields) and not all(
            value is not None for value in fields
        ):
            raise ValueError("账户持仓估值字段不完整")
        return self


class EntryCondition(BrokerModel):
    """入场及其资金动作共同依赖的观察窗口与最低卖价。"""

    identity: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    eligible_at: AwareDatetime
    expires_at: AwareDatetime
    minimum_ask: Decimal = Field(gt=0)
    protective_stop: Decimal | None = Field(
        default=None, gt=0, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def valid_window(self):
        """空窗口无法依赖有效报价，拒绝登记。"""
        if self.eligible_at >= self.expires_at:
            raise ValueError("条件观察截止必须晚于生效时间")
        return self

    @staticmethod
    def matches(*, eligible, expires, observed, now, ask, trigger, bid=None, stop=None):
        """决策、筹资与发送共用半开窗口。报价不能早于条件或晚于决策。"""
        return (
            eligible <= observed <= now < expires
            and (now - observed).total_seconds() <= 10
            and ask >= trigger
            and (stop is None or (bid is not None and bid > stop))
        )

    def satisfied(self, broker, now):
        """发出前重新向当前报价来源核实条件。"""
        if not self.eligible_at <= now < self.expires_at:
            return False
        try:
            quote = broker.latest_quote(self.symbol)
        except QuoteUnavailable:
            return False
        return self.accepts(quote, now)

    def accepts(self, quote, now):
        """用已经取得并绑定同一时钟的行情检查，避免复取不同版本。"""
        return quote.symbol == self.symbol and self.matches(
            eligible=self.eligible_at,
            expires=self.expires_at,
            observed=quote.observed_at,
            now=now,
            ask=quote.ask,
            trigger=self.minimum_ask,
            bid=quote.bid,
            stop=self.protective_stop,
        )


class BrokerOrderRequest(BrokerModel):
    """稳定客户订单身份；减仓声明必须由券商边界再次验证。"""

    client_order_id: str = Field(min_length=1, max_length=48)
    symbol: str = Field(min_length=1)
    side: Literal["buy", "sell"]
    quantity: Decimal = Field(gt=0)
    order_type: Literal["market", "limit", "stop"]
    limit_price: Decimal | None = Field(default=None, gt=0)
    stop_price: Decimal | None = Field(default=None, gt=0)
    time_in_force: Literal["day", "gtc"] = "day"
    reduce_only: bool = False
    position_id: str | None = None
    replaces_order_id: str | None = None
    original_client_id: str | None = Field(
        default=None, min_length=1, max_length=48, exclude_if=lambda v: v is None
    )
    arca_session: ArcaSession | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    submit_before: AwareDatetime | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    condition: EntryCondition | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @property
    def persistent_protection(self):
        """持续有效的减仓止损只受首次发送期限约束，撤换必须另有明确指令。"""
        return (
            self.reduce_only
            and self.order_type == "stop"
            and self.time_in_force == "gtc"
        )

    def preserves_protection(self, prior=None):
        """收尾只可建立持续止损或补足原票，不能减少覆盖、放宽触发价或切换方向。"""
        if not self.persistent_protection or self.condition or self.arca_session:
            return False
        if prior is None:
            return not self.replaces_order_id
        return (
            prior.persistent_protection
            and (prior.symbol, prior.side, prior.position_id)
            == (self.symbol, self.side, self.position_id)
            and self.quantity >= prior.quantity
            and (
                self.stop_price >= prior.stop_price
                if self.side == "sell"
                else self.stop_price <= prior.stop_price
            )
        )

    @model_validator(mode="after")
    def valid_price(self):
        """只接受与订单类型一致的价格参数。"""
        if self.original_client_id and not self.replaces_order_id:
            raise ValueError("原单引用仅用于修改")
        if self.arca_session and (
            self.order_type != "limit" or self.time_in_force != "day"
        ):
            raise ValueError("arca_segment_limit_day_only")
        if (self.order_type == "limit") != (self.limit_price is not None):
            raise ValueError("仅限价单必须提供 limit_price")
        if (self.order_type == "stop") != (self.stop_price is not None):
            raise ValueError("仅止损单必须提供 stop_price")
        return self


class BrokerOrderStatus(BrokerModel):
    """统一订单状态并保留原始券商状态。"""

    order_id: str
    request: BrokerOrderRequest
    state: Literal["open", "partially_filled", "filled", "canceled", "rejected"]
    filled_quantity: Decimal = Field(default=Decimal(0), ge=0)
    average_price: Decimal | None = None
    broker_status: str | None = None
    reason: str | None = Field(default=None, exclude_if=lambda v: v is None)
    submitted_at: AwareDatetime | None = None


class BrokerFillRecord(BrokerModel):
    """逐笔成交，费用为正支出，滑点已包含在成交价。"""

    fill_id: str
    order_id: str
    symbol: str
    side: Literal["buy", "sell"]
    quantity: Decimal = Field(gt=0)
    price: Decimal = Field(gt=0)
    commission: Decimal = Field(ge=0)
    occurred_at: AwareDatetime


class BrokerStatementEntry(BrokerModel):
    """标准对账记录；cash_amount 是有符号现金变化，费用为正支出。"""

    entry_id: str
    occurred_at: AwareDatetime
    kind: Literal[
        "fill", "conversion", "cash", "interest", "dividend", "fee", "adjustment"
    ]
    currency: str
    cash_amount: Decimal
    symbol: str | None = None
    quantity: Decimal | None = None
    price: Decimal | None = None
    commission: Decimal | None = None
    swap: Decimal = Decimal(0)
    realized_pnl: Decimal | None = None
    notional: Decimal | None = Field(default=None, ge=0)
    source: str
    client_order_id: str | None = None
    order_id: str | None = None
    position_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    linked_entry_id: str | None = None


class BrokerHealth(BrokerModel):
    """结构化连接状态，错误只输出代码，避免泄漏凭据。"""

    healthy: bool
    state: Literal["connected", "disconnected", "circuit_open", "unavailable"]
    error_code: str | None = None
    consecutive_failures: int = 0


def validate_order(
    request: BrokerOrderRequest, spec: BrokerSymbolSpec, *, at: datetime | None = None
) -> None:
    """所有适配器共用的精确十进制交易单位检查。"""
    if request.symbol != spec.symbol:
        raise ValueError("订单标的与合约规格不符")
    window = request.arca_session
    if window or spec.arca_segments:
        if (
            not window
            or window.segment not in spec.arca_segments
            or window.source != spec.arca_source
            or at is None
            or not window.contains(at)
            or not request.submit_before
            or not at < request.submit_before <= window.bounds[1]
        ):
            raise ValueError("arca_session_not_authorized")
    if spec.binance:
        if request.limit_price is None or at is None:
            raise ValueError("Binance 委托需要限价及核验时刻")
        if spec.binance.limit(request.quantity, request.limit_price, at) != (
            request.quantity,
            request.limit_price,
        ):
            raise ValueError("Binance 订单未对齐或低于最小名义金额")
    if request.quantity < spec.volume_min or request.quantity % spec.volume_step:
        raise ValueError("invalid_volume_step")
    if request.limit_price is not None and request.limit_price % spec.price_tick:
        raise ValueError("invalid_price_tick")
    if request.stop_price is not None and request.stop_price % spec.price_tick:
        raise ValueError("invalid_price_tick")


@runtime_checkable
class BrokerAdapter(Protocol):
    """通用部署只依赖此同步协议；具体连接和鉴权属于适配器。"""

    adapter_id: str

    def capabilities(self) -> BrokerCapabilities:
        """返回已实现能力。"""
        ...

    def connect(self) -> None:
        """建立并核验连接。"""
        ...

    def disconnect(self) -> None:
        """释放本适配器连接。"""
        ...

    def health(self) -> BrokerHealth:
        """读取结构化连接健康。"""
        ...

    def symbol_spec(self, symbol: str) -> BrokerSymbolSpec:
        """读取核验过的交易规格。"""
        ...

    def latest_quote(self, symbol: str) -> BrokerQuote:
        """读取实际双边报价。"""
        ...

    def account_snapshot(self) -> BrokerAccountSnapshot:
        """读取账户资金事实。"""
        ...

    def positions(self) -> list[BrokerPosition]:
        """读取部署可见持仓。"""
        ...

    def open_orders(self) -> list[BrokerOrderStatus]:
        """读取未结束委托。"""
        ...

    def submit_order(self, request: BrokerOrderRequest) -> BrokerOrderStatus:
        """校验并提交订单，未知发送结果不能自动重发。"""
        ...

    def cancel_order(self, order_id: str) -> None:
        """撤销归属已核验的委托。"""
        ...

    def fetch_statement_entries(
        self, start: datetime, end_exclusive: datetime
    ) -> list[BrokerStatementEntry]:
        """读取左闭右开区间的权威流水。"""
        ...


def validate_interval(start: datetime, end: datetime) -> None:
    """拒绝无时区或倒序的对账边界。"""
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("对账区间须包含时区且 start < end_exclusive")


class AccountSnapshotChanged(RuntimeError):
    """同一会话仍可用，但采集期间事实变化。不可据此放行新增风险。"""
