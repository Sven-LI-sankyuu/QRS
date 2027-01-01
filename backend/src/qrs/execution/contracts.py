"""账户接受的授权、委托和事实。时间带时区，当前执行单位为美元和整数股。"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Symbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,18}$")]
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")]
Money = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Shares = Annotated[int, Field(strict=True, gt=0)]
Mode = Literal["ACTIVE", "REDUCE_ONLY", "HALTED"]
EASTERN = ZoneInfo("America/New_York")


class Contract(BaseModel):
    """拒绝额外字段、非有限数值与可变委托。"""

    model_config = ConfigDict(
        extra="forbid", frozen=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class Quote(Contract):
    """分别保留两侧可知时间，零量或缺边由网关记为缺价。"""

    symbol: Symbol
    bid: Money
    ask: Money
    bid_at: AwareDatetime
    ask_at: AwareDatetime
    bid_size: Shares | None = None
    ask_size: Shares | None = None

    @property
    def observed_at(self):
        """以较老的一侧限制有效期。"""
        return min(self.bid_at, self.ask_at)

    def fresh(self, at, age):
        """两边均须已知且处于有效期内。"""
        return (
            self.ask >= self.bid
            and max(self.ask_at, self.bid_at) <= at
            and (at - self.observed_at).total_seconds() <= age
        )


class EntryCondition(Contract):
    """入场和为其卖出底仓共用同一触价条件，依赖的是目标证券的双边。"""

    identity: Key
    symbol: Symbol
    eligible_at: AwareDatetime
    expires_at: AwareDatetime
    minimum_ask: Money
    protective_stop: Money

    @model_validator(mode="after")
    def limits(self):
        """触发后必须仍有可用的止损距离和交易时间。"""
        if (
            self.eligible_at >= self.expires_at
            or self.protective_stop >= self.minimum_ask
        ):
            raise ValueError("入场触价、保护或触发窗口不符")
        return self

    def accepts(self, quote: Quote | None, at: datetime, max_age: float):
        """两侧都要在条件生效后实际到达，截止时刻不再有效。"""
        return bool(
            quote
            and quote.symbol == self.symbol
            and self.eligible_at <= quote.observed_at <= at < self.expires_at
            and quote.fresh(at, max_age)
            and quote.ask >= self.minimum_ask
            and quote.bid > self.protective_stop
        )


class OrderIntent(Contract):
    """业务动作只表达本人意图。账户推导身份、归属、减仓及随单保护。"""

    client_order_id: Key
    symbol: Symbol
    side: Literal["buy", "sell"]
    quantity: Shares
    limit_price: Money
    effective_at: AwareDatetime
    expires_at: AwareDatetime
    protect_at: Money | None = None
    condition: EntryCondition | None = None

    @model_validator(mode="after")
    def terms(self):
        """普通委托限价，保护为未穿价的多头止损。"""
        if self.effective_at >= self.expires_at:
            raise ValueError("委托窗口为空")
        if self.protect_at and (
            self.side != "buy" or self.protect_at >= self.limit_price
        ):
            raise ValueError("入场止损条件错误")
        if (trigger := self.condition) and (
            not trigger.eligible_at
            <= self.effective_at
            < self.expires_at
            <= trigger.expires_at
            or (
                self.side == "buy"
                and (
                    self.symbol != trigger.symbol
                    or self.protect_at != trigger.protective_stop
                    or self.limit_price < trigger.minimum_ask
                )
            )
            or (self.side == "sell" and self.symbol == trigger.symbol)
        ):
            raise ValueError("委托与筹资、入场依据不一致")
        return self


class RaiseStop(Contract):
    """在已确认的同一张保护票上提高止损价，不改变原票总量。"""

    client_order_id: Key
    symbol: Symbol
    stop_ref: Key
    quantity: Shares
    price: Money
    effective_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def terms(self):
        """提价请求必须独立命名且有明确的有效期。"""
        if (
            self.stop_ref == self.client_order_id
            or self.effective_at >= self.expires_at
        ):
            raise ValueError("同票调整缺少新动作身份或有效窗口")
        return self


class Sale(Contract):
    """整户退出仍按具体持仓归属逐票确认限价与有效期。"""

    owner: Key
    order: OrderIntent


class BaseBuyWindow(Contract):
    """只授权策略买入指定底仓。生效时刻与普通开仓分开，截止沿用只退出边界。"""

    symbol: Symbol
    start: AwareDatetime


class Scope(Contract):
    """冻结单个账户、策略版本的业务上限。停单及撤权另在账户事实内即时核验。"""

    broker: Literal["paper_sim", "alpaca", "ibkr"]
    environment: Literal["paper", "live"]
    account: Annotated[str, Field(pattern=r"^[a-f0-9]{20}$")]
    strategy: Key
    symbols: tuple[Symbol, ...]
    start: AwareDatetime
    stop_entry: AwareDatetime
    exit_only: AwareDatetime
    end: AwareDatetime
    session: Literal["overnight", "premarket", "regular", "simulation"]
    max_order: Money
    max_fraction: Annotated[Decimal, Field(gt=0, le=1)]
    daily_buy: Money
    max_shares: Shares
    max_working: Shares
    max_age: Annotated[float, Field(gt=0, le=10)]
    fee_reserve: Annotated[Decimal, Field(ge=0)]
    protection: Literal["required", "none"]
    require_settled: bool = Field(default=False, strict=True)
    base_symbols: tuple[Symbol, ...] = ()
    base_buy: BaseBuyWindow | None = None
    allow_stop_raise: bool = Field(default=False, strict=True)
    protect_seconds: Annotated[float, Field(gt=0)] | None = None
    send_seconds: Annotated[float, Field(gt=0)] | None = None
    offline_protection: bool = False
    tick: Money = Decimal("0.01")

    @model_validator(mode="after")
    def validate_scope(self):
        """阶段、能力和市场边界在首次可写之前确定。"""
        if not self.symbols or len(set(self.symbols)) != len(self.symbols):
            raise ValueError("证券映射为空或重复")
        if self.strategy == "manual":
            raise ValueError("人工仓归属不能作为策略身份")
        if self.require_settled and self.broker == "alpaca":
            raise ValueError("当前模拟接入缺少已结算美元读数")
        if self.base_symbols and (
            len(set(self.base_symbols)) != len(self.base_symbols)
            or not set(self.base_symbols) <= set(self.symbols)
            or self.protection != "required"
        ):
            raise ValueError("底仓须逐一列入冻结范围，普通交易仍须逐笔保护")
        if len(self.base_symbols) == len(self.symbols) and not self.base_buy:
            raise ValueError("仅含底仓的发布须限定可买合约和专用窗口")
        if not self.start < self.stop_entry <= self.exit_only < self.end:
            raise ValueError("交易与收尾窗口无效")
        if self.base_buy and (
            self.base_buy.symbol not in self.base_symbols
            or not self.stop_entry <= self.base_buy.start < self.exit_only
        ):
            raise ValueError("底仓买入须指定已授权底仓，窗口限于停开至只退出之间")
        if (self.protection == "required") != (self.protect_seconds is not None):
            raise ValueError("保护责任和期限必须同时声明")
        if self.allow_stop_raise and self.protection != "required":
            raise ValueError("调高止损须先有逐笔保护约定")
        if self.send_seconds and (
            not self.protect_seconds or self.send_seconds > self.protect_seconds
        ):
            raise ValueError("保护首次写出期限不能超过核实期限")
        if self.offline_protection:
            raise ValueError("当前账户逐笔补挂无法确保整机离线期间新成交即时受保")
        if self.broker == "paper_sim":
            if self.environment != "paper" or self.session != "simulation":
                raise ValueError("本地撮合只接受隔离模拟时钟")
            return self
        if self.environment == "live":
            raise ValueError("实盘交易路径尚未独立验收")
        if self.tick != Decimal("0.01"):
            raise ValueError("外部演练仅验收美股一美分价格步长")
        if self.broker == "alpaca":
            if (
                self.protection != "none"
                or self.session not in {"overnight", "premarket"}
                or self.max_shares != 1
                or self.max_working != 1
                or self.max_fraction > Decimal(".1")
                or self.max_order > 1000
                or self.end - self.exit_only < timedelta(minutes=5)
            ):
                raise ValueError("外部延长时段只验收单股单票的限价模拟")
        elif self.session != "regular":
            raise ValueError("盈透模拟仅验收常规时段")
        day = self.trade_day(self.start)
        opening, closing = {
            "overnight": (-4, 4),
            "premarket": (4, 9.5),
            "regular": (9.5, 16),
        }[self.session]
        zero = datetime.combine(day, time(), EASTERN)
        if day.weekday() > 4 or not zero + timedelta(
            hours=opening
        ) <= self.start < self.end <= zero + timedelta(hours=closing):
            raise ValueError("授权超出美东时段")
        return self

    @staticmethod
    def trade_day(at: datetime):
        """同一夜间盘跨过美东午夜，仍归属同一交易日。"""
        return (at.astimezone(EASTERN) + timedelta(hours=4)).date()

    def validate_price(self, price):
        """价格阶梯不合格时拒绝，平台不改策略价格。"""
        if price % self.tick or (self.broker != "paper_sim" and price < 1):
            raise ValueError("价格不符合已验收的报价范围或步长")


class Command(Contract):
    """单张原票的一次写出，同票改量包含已成交数量。"""

    action: Key
    ref: Key
    ticket: str | None
    op: Literal["submit", "replace", "cancel"]
    kind: Literal["limit", "stop"]
    symbol: Symbol
    side: Literal["buy", "sell"]
    quantity: Shares
    price: Money
    owner: Key
    source: Literal["strategy", "manual", "protection", "expiry"]
    expires_at: AwareDatetime
    epoch: int
    release: str
    protect_at: Money | None = None
    condition: EntryCondition | None = None
    effective_at: AwareDatetime | None = None

    @property
    def tif(self):
        """普通单当日有效，随仓保护长期有效。"""
        return "gtc" if self.kind == "stop" else "day"


class Report(Contract):
    """券商的原票条款和累计成交。已成交量单独等逐笔核清。"""

    ref: Key
    ticket: str = Field(min_length=1)
    broker_ref: str | None = Field(default=None, min_length=1)
    symbol: Symbol
    side: Literal["buy", "sell"]
    kind: Literal["limit", "stop"]
    tif: Literal["day", "gtc"]
    price: Money
    quantity: Shares
    filled: Annotated[int, Field(ge=0, strict=True)]
    trigger_mismatch: bool = Field(default=False, strict=True)
    state: Literal[
        "pending", "working", "canceling", "filled", "canceled", "rejected", "inactive"
    ]
    at: AwareDatetime

    @model_validator(mode="after")
    def total(self):
        """只承认条款内的确切累计量。"""
        if self.trigger_mismatch and self.kind != "stop":
            raise ValueError("只有止损原票可以标记触发条件不符")
        if self.filled > self.quantity or (
            self.state == "filled" and self.filled != self.quantity
        ):
            raise ValueError("券商订单终态与数量不符")
        return self


class Fill(Contract):
    """正买负卖，保留原票与独立逐笔身份。"""

    entry_id: str = Field(min_length=1)
    ref: Key
    ticket: str = Field(min_length=1)
    broker_ref: str | None = Field(default=None, min_length=1)
    symbol: Symbol
    quantity: int = Field(strict=True)
    price: Money
    at: AwareDatetime
    order_source: Literal["strategy", "manual", "protection"] | None = None

    @property
    def client_order_id(self):
        """业务回调依赖原请求身份。"""
        return self.ref


class Fee(Contract):
    """逐笔费用允许返还。未收到费用时单独保留未结身份。"""

    entry_id: str = Field(min_length=1)
    amount: Decimal
    currency: Literal["USD"]
    at: AwareDatetime


class AccountFee(Contract):
    """没有逐笔引用的账户扣费。业务日与实际入账时间分开保存。"""

    category: str = Field(min_length=1)
    business_day: date
    at: AwareDatetime
    amount: Money
    currency: Literal["USD"]


class Snapshot(Contract):
    """原币现金默认要求精确相等。已验证有限显示精度时显式声明最小显示单位。"""

    account: str
    at: AwareDatetime
    cash: Decimal
    equity: Money
    positions: dict[Symbol, Shares]
    open_tickets: tuple[str, ...]
    currency: Literal["USD"]
    account_fees: dict[Annotated[str, Field(min_length=1)], AccountFee] | None = None
    cash_unit: Annotated[Decimal, Field(gt=0, le=Decimal("0.0001"))] | None = None
    position_values: dict[Symbol, Money] | None = None
    settled: Decimal | None = None

    @model_validator(mode="after")
    def currency_precision(self):
        """原值必须落在声明的显示精度上，禁止对更精确的原件先行取整。"""
        if self.cash_unit and self.cash % self.cash_unit:
            raise ValueError("现金显示精度与原值不一致")
        if (
            self.position_values is not None
            and self.positions.keys() != self.position_values.keys()
        ):
            raise ValueError("证券市值必须与同次持仓逐一对应")
        return self


class Portfolio(Contract):
    """已核实的资金与各归属合计，另列本策略的持仓、保护及未结原单。"""

    equity: Money
    cash: Decimal
    free: Decimal
    reserved: Decimal
    fee_hold: Decimal
    remaining: Decimal
    spent: Decimal
    bought: Decimal
    quantities: dict[str, int]
    managed: dict[str, int]
    protected: dict[str, int]
    stops: dict[Symbol, Report] = Field(default_factory=dict)
    open_orders: tuple[str, ...]
    position_values: dict[Symbol, Money] | None = None
    settled: Decimal | None = None
    snapshot_at: AwareDatetime | None = None


class Context(Contract):
    """时点可见输入。策略没有连接或账户控制对象。"""

    decision_at: AwareDatetime
    available_at: AwareDatetime
    input_version: str = Field(min_length=1)
    quotes: dict[str, Quote]
    portfolio: Portfolio
    features: dict

    @model_validator(mode="after")
    def visible(self):
        """分侧拒绝未来价格。"""
        if self.available_at > self.decision_at or any(
            k != q.symbol or max(q.bid_at, q.ask_at) > self.decision_at
            for k, q in self.quotes.items()
        ):
            raise ValueError("输入使用了未来事实")
        return self


class Decision(Contract):
    """同一观察输入可以经实时触发或按已知时间回放。"""

    available_at: AwareDatetime
    features: dict
    signal_at: AwareDatetime | None = None
    input_version: str | None = None


class MarketInput(Contract):
    """窗口的唯一身份必须与决策引用一致。"""

    event_id: str = Field(min_length=1)
    decision: Decision
    quote_symbols: tuple[Symbol, ...] = ()
    history_after: dict[Symbol, AwareDatetime] = Field(default_factory=dict)

    def check(self, at):
        """账户只交付当前时刻可知的信号。"""
        d = self.decision
        if (
            d.available_at > at
            or (d.signal_at and d.signal_at > d.available_at)
            or d.input_version not in (None, self.event_id)
            or len(set(self.quote_symbols)) != len(self.quote_symbols)
        ):
            raise ValueError("观察身份或输入水位不符")


class Frame(Contract):
    """模拟行情的实际到达时刻、成交深度和可选决策条件。"""

    at: AwareDatetime
    quotes: tuple[Quote, ...]
    input: MarketInput | None = None

    def check(self, scope, now):
        """历史与本机撮合共用时间顺序、合约、双边和深度约束。"""
        if self.at < now or any(
            q.symbol not in scope.symbols
            or not q.fresh(self.at, scope.max_age)
            or not q.bid_size
            or not q.ask_size
            for q in self.quotes
        ):
            raise ValueError("模拟时钟、合约、双边或深度无效")
        if self.input:
            self.input.check(self.at)
