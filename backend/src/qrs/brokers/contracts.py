"""定义券商同步边界与严格事实模型；数量按券商单位，金额按账户币种。"""

from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from qrs.data.instruments.binance import BinanceInstrument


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


class BrokerSymbolSpec(BrokerModel):
    """保存实时核验的交易单位、价格步长和账户模式。"""

    symbol: str = Field(min_length=1)
    contract_size: Decimal = Field(gt=0)
    volume_min: Decimal = Field(gt=0)
    volume_step: Decimal = Field(gt=0)
    price_tick: Decimal = Field(gt=0)
    currency: str = Field(pattern=r"^(?:[A-Z]{3}|USDT)$")
    binance: BinanceInstrument | None = None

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

    @model_validator(mode="after")
    def valid_window(self):
        """空窗口无法依赖有效报价，拒绝登记。"""
        if self.eligible_at >= self.expires_at:
            raise ValueError("条件观察截止必须晚于生效时间")
        return self

    def satisfied(self, broker, now):
        """在发送端再次确认同一条件，失价时禁止本次动作。"""
        if not self.eligible_at <= now < self.expires_at:
            return False
        try:
            quote = broker.latest_quote(self.symbol)
        except QuoteUnavailable:
            return False
        return (
            quote.symbol == self.symbol
            and self.eligible_at <= quote.observed_at <= now
            and (now - quote.observed_at).total_seconds() <= 10
            and quote.ask >= self.minimum_ask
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
    condition: EntryCondition | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def valid_price(self):
        """只接受与订单类型一致的价格参数。"""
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
    kind: Literal["fill", "cash", "interest", "dividend", "fee", "adjustment"]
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
