"""定义单资产复盘的来源能力、真实 K 线与权益观测，供两端只读查询共用。"""

from pydantic import BaseModel, ConfigDict, Field

from qrs.strategy.query.activity_models import ActivityResponse


class ReviewQuote(BaseModel):
    """交易日和原始可知时刻分列，买卖笔数只统计已归属成交。"""

    date: str
    at: str
    close: float | None
    buy_count: int = 0
    sell_count: int = 0


class ReviewPricePath(BaseModel):
    """比较窗口中已读取的单条走势。"""

    symbol: str
    currency: str
    prices: list[ReviewQuote]
    trade_note: str | None = None
    trade_reason: str | None = None


class ReviewCapabilities(BaseModel):
    """交易范围独立于行情和权益能力，组合聚焦时单独指定标的。"""

    source_id: str
    revision: str
    available: bool
    reason: str | None = None
    instrument_id: str | None = None
    symbols: list[str] = Field(default_factory=list)
    scope: str = "unknown"
    price_adjustment: str | None = None
    default_interval: str | None = None
    daily_reference: str | None = None
    daily_paths: list[ReviewPricePath] | None = None
    through: str | None = None
    input_versions: list[str] = Field(default_factory=list)
    feed_id: str | None = None
    feed_revision: str | None = None
    native_interval: str | None = None
    intervals: list[str] = Field(default_factory=list)
    start: str | None = None
    end: str | None = None
    calendar: str | None = None
    timezone: str | None = None
    currency: str | None = None
    price_currency: str | None = None
    account_only: bool = False
    time_basis: str | None = None
    has_daily_equity: bool = False
    has_daily_positions: bool = False
    has_intraday_equity: bool = False
    intraday_equity_reason: str | None = None
    first_observations: dict[str, str | None] = Field(default_factory=dict)
    common_observation: str | None = None
    comparison_timeline: list[int] = Field(default_factory=list)
    comparison_errors: dict[str, str] = Field(default_factory=dict)


class CandleBar(BaseModel):
    """一根具有明确会话与半开时间区间的真实或严格聚合 K 线。"""

    model_config = ConfigDict(allow_inf_nan=False)
    input_version: str | None = None
    release_id: str | None = None
    open_at: str
    close_at: str
    session_date: str
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    session_close: bool = False
    available_at: str | None = None


class ReviewCandles(BaseModel):
    """固定来源版本的有界行情页；缺失桶保持缺口。"""

    source_id: str
    revision: str
    interval: str
    bars: list[CandleBar]
    has_more_before: bool
    has_more_after: bool
    incomplete_buckets: int = 0
    gaps: list[str] = Field(default_factory=list)
    window_start: str
    window_end: str
    activity: ActivityResponse | None = None


class ReviewEquityPoint(BaseModel):
    """实际账户权益观测，不插值；收益始终取同一冻结期初资金。"""

    at: str
    session_date: str | None = None
    equity: float | None
    cash: float | None = None
    market_value: float | None = None
    pnl: float | None = None
    net_position: float | None = None
    return_pct: float | None
    drawdown_pct: float | None


class ReviewEquity(BaseModel):
    """日终基线之外的可选权益路径与取样边界。"""

    source_id: str
    revision: str
    available: bool
    reason: str | None = None
    points: list[ReviewEquityPoint] = Field(default_factory=list)
    observed_count: int = 0
    sampled: bool = False
    max_drawdown_pct: float | None = None
    daily_max_drawdown_pct: float | None = None
    total_turnover: float | None = None
    cumulative_turnover_ratio_percent: float | None = None
    average_daily_turnover_ratio_percent: float | None = None
    daily_endpoints_covered: bool = False
    resolution: str = "intraday"
    return_basis: str = "investment_return"
