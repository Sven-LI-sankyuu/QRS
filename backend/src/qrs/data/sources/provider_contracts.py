"""定义外部数据获取的严格配置、来源能力和确定性分块规则。

这些合同服务于来源快照建库；正式行情与历史可知研究继续使用各自的实验合同。
配置按真实数据类型校验，再展开可独立保存与恢复的请求块。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from qrs.data.instruments.instruments import InstrumentMapping

SafeId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Symbol = Annotated[str, Field(pattern=r"^[A-Z0-9][A-Z0-9._-]{0,31}$")]


def ingestion_request_hash(value: Any) -> str:
    """计算稳定 JSON 的内容摘要，拒绝非有限浮点数。"""
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


class StrictModel(BaseModel):
    """拒绝未知参数，防止请求参数被静默忽略。"""

    model_config = ConfigDict(extra="forbid")


class PeriodQuery(StrictModel):
    """为来源请求定义包含起点、不包含终点的日期范围。"""

    start: date
    end_exclusive: date

    @model_validator(mode="after")
    def check_period(self) -> PeriodQuery:
        """拒绝空区间和反向区间。"""
        if self.start >= self.end_exclusive:
            raise ValueError("start 必须早于 end_exclusive")
        return self


class EquitySymbolsQuery(PeriodQuery):
    """为股票行情请求验证有序标的集合。"""

    symbols: list[Symbol] = Field(min_length=1)

    @field_validator("symbols")
    @classmethod
    def unique_symbols(cls, values: list[str]) -> list[str]:
        """保留用户顺序，同时拒绝重复标的。"""
        if len(values) != len(set(values)):
            raise ValueError("symbols 含重复标的")
        return values


class MassiveBarsQuery(EquitySymbolsQuery):
    """冻结原始日内行情；小时来源可整段获取，分钟来源按月续传。"""

    kind: Literal["massive_bars"]
    adjusted: Literal[False] = False
    interval: Literal["1m", "1h"] = "1m"
    chunk_period: Literal["month", "full_range"] = "month"

    @model_validator(mode="after")
    def check_chunk_period(self) -> MassiveBarsQuery:
        """限制分钟库按月提交，整段分块仅用于紧凑的小时来源。"""
        if self.interval == "1m" and self.chunk_period != "month":
            raise ValueError("分钟来源必须使用 chunk_period=month")
        return self


class MassiveSecurityMasterQuery(PeriodQuery):
    """冻结每个美国交易日的 Massive 时点证券参考目录。"""

    kind: Literal["massive_security_master"]
    market: Literal["stocks"] = "stocks"
    locale: Literal["us"] = "us"
    active: Literal[True] = True
    session_calendar: Literal["XNYS"] = "XNYS"
    page_size: Literal[1000] = 1000
    security_types: list[Literal["CS", "ADRC", "OS", "NYRS"]] = Field(
        default_factory=list
    )

    @field_validator("security_types")
    @classmethod
    def unique_security_types(cls, values: list[str]) -> list[str]:
        """允许完整目录或公司证券子集，并拒绝重复请求流。"""
        if len(values) != len(set(values)):
            raise ValueError("security_types 含重复证券类型")
        return values


class MassiveTickerDetailPoint(StrictModel):
    """定义一个代码在一个历史日期的 Ticker Overview 查询点。"""

    source_symbol: Symbol
    reference_date: date


class MassiveTickerDetailsQuery(StrictModel):
    """冻结稀疏历史 Ticker Overview，用于探索阶段的市值锚点。"""

    kind: Literal["massive_ticker_details"]
    points: list[MassiveTickerDetailPoint] = Field(min_length=1)
    market: Literal["stocks"] = "stocks"
    locale: Literal["us"] = "us"

    @model_validator(mode="after")
    def validate_points(self) -> MassiveTickerDetailsQuery:
        """要求查询点有序且同一代码日期不重复。"""
        ordered = sorted(
            self.points, key=lambda item: (item.source_symbol, item.reference_date)
        )
        if self.points != ordered:
            raise ValueError("points 必须按代码和日期排序")
        identities = [(item.source_symbol, item.reference_date) for item in self.points]
        if len(identities) != len(set(identities)):
            raise ValueError("points 含重复代码日期")
        return self


class MassiveNewsQuery(EquitySymbolsQuery):
    """按月冻结全市场新闻原文，并只标准化所需证券的事件关系。"""

    kind: Literal["massive_news"]
    chunk_period: Literal["month"] = "month"
    page_size: Literal[1000] = 1000


class AlpacaBarsQuery(EquitySymbolsQuery):
    """冻结 Alpaca 股票行情覆盖范围及证券映射日期，IEX 可供同源运行预热。"""

    kind: Literal["alpaca_bars"]
    interval: Literal["1m", "1d"]
    feed: Literal["sip", "iex"] = "sip"
    adjustment: Literal["raw", "split"]
    asof: date | Literal["-"]
    chunk_period: Literal["month", "full_range"]

    @model_validator(mode="after")
    def check_chunk_period(self) -> AlpacaBarsQuery:
        """分钟线按月恢复，日线整段获取，避免产生含义相同的配方。"""
        if self.feed == "iex" and (self.interval != "1m" or self.adjustment != "raw"):
            raise ValueError("IEX 来源快照仅开放 raw 一分钟运行预热")
        expected = "month" if self.interval == "1m" else "full_range"
        if self.chunk_period != expected:
            raise ValueError(f"{self.interval} 必须使用 chunk_period={expected}")
        return self


class AlpacaBarWindow(PeriodQuery):
    """冻结一个稳定证券身份对应的 Alpaca 代码与分钟日期窗口。"""

    instrument_id: Annotated[str, Field(pattern=r"^figi:[A-Z0-9]+$")]
    source_symbol: Symbol


class AlpacaWindowBarsQuery(StrictModel):
    """按候选状态生成的稀疏窗口获取 Alpaca SIP 一分钟行情。"""

    kind: Literal["alpaca_window_bars"]
    windows: list[AlpacaBarWindow] = Field(min_length=1)
    interval: Literal["1m"] = "1m"
    feed: Literal["sip"] = "sip"
    adjustment: Literal["split"] = "split"
    asof: date
    chunk_period: Literal["month"] = "month"
    discovery_dataset_id: SafeId
    discovery_revision: SafeId
    discovery_manifest_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    discovery_quality_report_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    rank_cap: int = Field(ge=1)
    observation_sessions: int = Field(ge=1)
    acquisition_end_exclusive: date
    window_policy: Literal["ranked_fixed_session_union_v1"] = (
        "ranked_fixed_session_union_v1"
    )

    @model_validator(mode="after")
    def validate_windows(self) -> AlpacaWindowBarsQuery:
        """要求窗口有序、已合并，并保持代码到稳定身份的一对一关系。"""
        ordered = sorted(
            self.windows,
            key=lambda item: (
                item.source_symbol,
                item.start,
                item.end_exclusive,
                item.instrument_id,
            ),
        )
        if self.windows != ordered:
            raise ValueError("windows 必须按代码和日期排序")
        identities: dict[str, str] = {}
        previous: AlpacaBarWindow | None = None
        for window in self.windows:
            known = identities.setdefault(window.source_symbol, window.instrument_id)
            if known != window.instrument_id:
                raise ValueError("同一 Alpaca 代码映射到多个稳定证券身份")
            if window.end_exclusive > self.acquisition_end_exclusive:
                raise ValueError("窗口超过 acquisition_end_exclusive")
            if (
                previous is not None
                and previous.source_symbol == window.source_symbol
                and window.start <= previous.end_exclusive
            ):
                raise ValueError("同一代码的重叠或相邻窗口必须先合并")
            previous = window
        return self


class IbkrBarsQuery(EquitySymbolsQuery):
    """冻结已确认的美国证券合约，首期只开放常规时段一分钟成交线。"""

    kind: Literal["ibkr_bars"]
    interval: Literal["1m"] = "1m"
    what_to_show: Literal["TRADES"] = "TRADES"
    use_rth: Literal[True] = True
    chunk_policy: Literal["xnys_session_day_v1"] = "xnys_session_day_v1"
    price_semantics: Literal["ibkr_trades_split_adjusted"] = (
        "ibkr_trades_split_adjusted"
    )
    mappings: list[InstrumentMapping] = Field(min_length=1)

    @model_validator(mode="after")
    def check_mappings(self) -> IbkrBarsQuery:
        """映射必须逐股完整、唯一、美元计价且含已确认 conId。"""
        if [item.source_symbol for item in self.mappings] != self.symbols:
            raise ValueError("mappings 必须按顺序完整覆盖 symbols")
        if len({item.ibkr_conid for item in self.mappings}) != len(self.mappings):
            raise ValueError("IBKR conId 必须唯一")
        for item in self.mappings:
            if (
                item.source_id != "ibkr"
                or item.currency != "USD"
                or item.ibkr_exchange != "SMART"
                or item.exchange != "SMART"
                or item.ibkr_conid is None
                or not item.ibkr_primary_exchange
                or item.instrument_id != f"us_equity:{item.source_symbol}"
                or item.vt_symbol != f"{item.source_symbol}.SMART"
                or not item.revision
            ):
                raise ValueError("IBKR 映射缺少已确认合约或美国美元证券身份")
        return self


class FredSelectionQuery(PeriodQuery):
    """验证 FRED 有序序列选择，保持来源代码稳定。"""

    series_ids: list[Symbol] = Field(min_length=1)

    @field_validator("series_ids")
    @classmethod
    def unique_series(cls, values: list[str]) -> list[str]:
        """拒绝重复序列，避免相同请求产生两份事实。"""
        if len(values) != len(set(values)):
            raise ValueError("series_ids 含重复序列")
        return values


class FredSeriesQuery(FredSelectionQuery):
    """获取原单位、原频率的当前快照，不声明历史版本能力。"""

    kind: Literal["fred_series"]


class FredHistoryQuery(FredSelectionQuery):
    """冻结官方完整版本查询与日期精度政策，保留全部原始单位。"""

    kind: Literal["fred_history"]
    realtime_start: date
    realtime_end: date
    output_type: Literal[1] = 1
    units: Literal["lin"] = "lin"
    page_size: int = Field(default=10000, ge=1, le=100000)
    availability_policy: Literal["next_day_america_chicago"] = (
        "next_day_america_chicago"
    )
    definition_version: Literal["us-macro-native-v1"] = "us-macro-native-v1"
    update_policy: Literal[
        "full_history_reconciliation", "incremental_with_periodic_full_reconciliation"
    ] = "full_history_reconciliation"
    incremental_start: date | None = None

    @model_validator(mode="after")
    def check_history(self) -> FredHistoryQuery:
        """首批只开放已核实含义的序列，拒绝未来观察期和无效版本窗口。"""
        if set(self.series_ids) - {"DGS2", "DGS10", "FEDFUNDS", "CPIAUCSL", "UNRATE"}:
            raise ValueError("fred_history 只支持首批五个已定义的美国序列")
        if self.realtime_start != self.start:
            raise ValueError("首批版本窗口必须从观察起点开始，完整核对起点后的修订")
        if self.realtime_end < self.start:
            raise ValueError("版本截止日不能早于观察区间起点")
        if self.end_exclusive > self.realtime_end + timedelta(days=1):
            raise ValueError("观察区间不能超过版本截止日")
        if self.incremental_start is not None:
            if self.update_policy != "incremental_with_periodic_full_reconciliation":
                raise ValueError("增量窗口要求增量更新政策")
            if not self.start <= self.incremental_start <= self.realtime_end:
                raise ValueError("增量版本窗口超出历史覆盖范围")
        return self


class OpenBBEquityQuery(EquitySymbolsQuery):
    """冻结 OpenBB Yahoo 日线及两种复权结果，供完整日历审计。"""

    kind: Literal["openbb_equity"] = "openbb_equity"
    interval: Literal["1d"] = "1d"
    coverage_policy: Literal["full_request", "per_symbol"] = "full_request"


class SecFilingsQuery(PeriodQuery):
    """按明确的发行人 CIK 获取披露目录，避免用当前 ticker 猜历史身份。"""

    kind: Literal["sec_filings"]
    ciks: list[Annotated[str, Field(pattern=r"^\d{10}$")]] = Field(min_length=1)
    form_types: list[Literal["10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A"]] = [
        "10-K",
        "10-K/A",
        "10-Q",
        "10-Q/A",
        "8-K",
        "8-K/A",
    ]

    @field_validator("ciks", "form_types")
    @classmethod
    def unique_values(cls, values: list[str]) -> list[str]:
        """要求选择非空且没有重复。"""
        if not values or len(values) != len(set(values)):
            raise ValueError("CIK 和表单类型必须非空且不能重复")
        return values


class SecIssuer(StrictModel):
    """冻结发行人与证券的有界关系，历史证据由配置明确提供。"""

    cik: Annotated[str, Field(pattern=r"^\d{10}$")]
    instrument_id: str = Field(pattern=r"^us_equity:[A-Z0-9._-]+$")
    valid_from: date
    valid_to: date
    evidence: str = Field(min_length=1)
    mapping_status: Literal["current_sample", "historically_verified"]

    @model_validator(mode="after")
    def check_interval(self) -> SecIssuer:
        """要求关系区间非空。"""
        if self.valid_from >= self.valid_to:
            raise ValueError("发行人关系的 valid_to 必须晚于 valid_from")
        return self


class SecFinancialQuery(SecFilingsQuery):
    """冻结官方财务事实、P0 原文与附件、字段映射和公开延迟政策。"""

    kind: Literal["sec_financial"]
    access_method: Literal["official_sec"] = "official_sec"
    contact_email: str = Field(pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    issuers: list[SecIssuer] = Field(min_length=1)
    mapping_version: Literal["sec-core-us-gaap-v1"] = "sec-core-us-gaap-v1"
    parser_version: Literal["sec-inline-text-v1"] = "sec-inline-text-v1"
    availability_policy: Literal["accepted_plus_1h"] = "accepted_plus_1h"
    attachment_policy: Literal["primary_and_text_ex99"] = "primary_and_text_ex99"
    universe_id: SafeId | None = None
    universe_revision: SafeId | None = None
    symbols: list[Symbol] = Field(default_factory=list)
    unmapped_symbols: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_issuers(self) -> SecFinancialQuery:
        """要求完整且无重叠的证券关系，禁止暗中缩小 P0 表单范围。"""
        if set(self.ciks) != {item.cik for item in self.issuers}:
            raise ValueError("issuers 必须完整覆盖 ciks")
        if (self.universe_id is None) != (self.universe_revision is None):
            raise ValueError("universe_id 与 universe_revision 必须同时指定")
        mapped = {item.instrument_id.split(":", 1)[1] for item in self.issuers}
        if self.symbols and (
            set(self.symbols) != mapped | set(self.unmapped_symbols)
            or mapped & set(self.unmapped_symbols)
        ):
            raise ValueError("完整股票池必须逐股给出发行人关系或明确缺口")
        if set(self.form_types) != {"10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A"}:
            raise ValueError("sec_financial 必须获取完整 P0 表单集合")
        for i, item in enumerate(self.issuers):
            if item.valid_from > self.start or item.valid_to < self.end_exclusive:
                raise ValueError("首批发行人关系必须覆盖完整请求区间")
            for other in self.issuers[:i]:
                if item.instrument_id == other.instrument_id:
                    raise ValueError("首批证券只能对应一个明确冻结的发行人")
        return self


class SecIndustryQuery(PeriodQuery):
    """保存季度及明确指定的月度尾段，冻结逐申报行业和可用时间假设。"""

    kind: Literal["sec_industry"]
    contact_email: str = Field(pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    issuers: list[SecIssuer] = Field(min_length=1)
    classification: Literal["SEC-SIC"] = "SEC-SIC"
    monthly_from: date | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="从指定季度首月起改取完整月度附注档案；此前保持季度来源，缺省保持旧季度请求身份。",
    )
    availability_policy: Literal["filing_next_day_new_york"] = (
        "filing_next_day_new_york"
    )

    @model_validator(mode="after")
    def check_issuers(self) -> SecIndustryQuery:
        """证券关系覆盖请求；季度来源与明确月度尾段均须完整。"""
        if len({x.instrument_id for x in self.issuers}) != len(self.issuers):
            raise ValueError("行业请求的证券关系必须唯一")
        if self.monthly_from is None:
            if self.end_exclusive.day != 1 or self.end_exclusive.month not in {
                1,
                4,
                7,
                10,
            }:
                raise ValueError("SEC季度行业请求必须截止于完整季度边界")
        elif (
            self.monthly_from.day != 1
            or self.monthly_from.month not in {1, 4, 7, 10}
            or not self.start <= self.monthly_from < self.end_exclusive
            or self.end_exclusive.day != 1
        ):
            raise ValueError(
                "SEC月度尾段须从请求内的季度首日开始，并截止于完整月份边界"
            )
        if any(
            x.valid_from > self.start or x.valid_to < self.end_exclusive
            for x in self.issuers
        ):
            raise ValueError("行业请求超出发行人关系证据区间")
        return self


class DeribitChainQuery(StrictModel):
    """获取声明日期的当前 BTC 反向期权链，日期不能用来请求历史链。"""

    kind: Literal["deribit_option_chain"]
    currency: Literal["BTC"] = "BTC"
    capture_date: date


class IngestRequest(StrictModel):
    """定义可以跨进程恢复的完整数据集获取配方。"""

    schema_version: Literal["1.0"] = "1.0"
    dataset_id: SafeId
    description: str = Field(min_length=1)
    query: Annotated[
        MassiveBarsQuery
        | MassiveSecurityMasterQuery
        | MassiveTickerDetailsQuery
        | MassiveNewsQuery
        | AlpacaBarsQuery
        | AlpacaWindowBarsQuery
        | IbkrBarsQuery
        | FredSeriesQuery
        | FredHistoryQuery
        | SecFilingsQuery
        | SecFinancialQuery
        | SecIndustryQuery
        | OpenBBEquityQuery
        | DeribitChainQuery,
        Field(discriminator="kind"),
    ]
    allow_empty_chunks: bool = False
    timeout_seconds: float = Field(default=30, gt=0, le=300)
    max_attempts: int = Field(default=1, ge=1, le=8)
    parent_revision: SafeId | None = None

    @model_validator(mode="after")
    def check_retry_support(self) -> IngestRequest:
        """OpenBB 内部网络策略由其维护，禁止承诺未实现的外层重试。"""
        if (
            self.query.kind
            not in {
                "massive_bars",
                "massive_security_master",
                "massive_ticker_details",
                "massive_news",
                "alpaca_bars",
                "alpaca_window_bars",
                "fred_history",
                "sec_financial",
                "sec_industry",
            }
            and self.max_attempts != 1
        ):
            raise ValueError("该获取入口只支持 max_attempts=1")
        if self.parent_revision is not None and self.query.kind not in {
            "fred_history",
            "sec_financial",
        }:
            raise ValueError("parent_revision 仅用于已实现的历史更新入口")
        if isinstance(self.query, FredHistoryQuery):
            if (
                self.query.incremental_start is not None
                and self.parent_revision is None
            ):
                raise ValueError("增量获取必须指定 parent_revision")
        return self

    @property
    def source_id(self) -> str:
        """从查询类型确定唯一来源，不接受互相矛盾的来源参数。"""
        return {
            "massive_bars": "massive",
            "massive_security_master": "massive",
            "massive_ticker_details": "massive",
            "massive_news": "massive",
            "alpaca_bars": "alpaca",
            "alpaca_window_bars": "alpaca",
            "ibkr_bars": "ibkr",
            "fred_series": "fred",
            "fred_history": "fred",
            "sec_filings": "sec",
            "sec_financial": "sec",
            "sec_industry": "sec",
            "openbb_equity": "openbb_yfinance",
            "deribit_option_chain": "deribit",
        }[self.query.kind]


class RequestChunk(StrictModel):
    """保存一个可独立获取、校验和提交的来源请求块。"""

    key: str
    subject: str
    start: date
    end_exclusive: date


def plan_chunks(request: IngestRequest) -> list[RequestChunk]:
    """Massive 按月或整段、IBKR 按交易日，其余来源按单一主体切块。"""
    query = request.query
    if isinstance(query, AlpacaWindowBarsQuery):
        result: list[RequestChunk] = []
        for window in query.windows:
            start = window.start
            while start < window.end_exclusive:
                next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
                end = min(window.end_exclusive, next_month)
                result.append(
                    RequestChunk(
                        key=f"{len(result):06d}",
                        subject=window.source_symbol,
                        start=start,
                        end_exclusive=end,
                    )
                )
                start = end
        return result
    if isinstance(query, MassiveSecurityMasterQuery):
        import exchange_calendars as xcals

        sessions = xcals.get_calendar(query.session_calendar).sessions_in_range(
            query.start,
            query.end_exclusive - timedelta(days=1),
        )
        if not len(sessions):
            raise ValueError("请求范围没有可获取的交易日")
        return [
            RequestChunk(
                key=f"{index:06d}",
                subject=session.date().isoformat(),
                start=session.date(),
                end_exclusive=session.date() + timedelta(days=1),
            )
            for index, session in enumerate(sessions)
        ]
    if isinstance(query, MassiveTickerDetailsQuery):
        detail_chunks = [
            RequestChunk(
                key=f"{index:06d}",
                subject=point.source_symbol,
                start=point.reference_date,
                end_exclusive=point.reference_date + timedelta(days=1),
            )
            for index, point in enumerate(query.points)
        ]
        return detail_chunks
    if isinstance(query, MassiveNewsQuery):
        result = []
        start = query.start
        while start < query.end_exclusive:
            next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
            end = min(query.end_exclusive, next_month)
            result.append(
                RequestChunk(
                    key=f"{len(result):06d}",
                    subject="all",
                    start=start,
                    end_exclusive=end,
                )
            )
            start = end
        return result
    if isinstance(query, DeribitChainQuery):
        return [
            RequestChunk(
                key="000000",
                subject=query.currency,
                start=query.capture_date,
                end_exclusive=query.capture_date + timedelta(days=1),
            )
        ]
    if isinstance(query, SecIndustryQuery):
        result = []
        start = query.start.replace(month=(query.start.month - 1) // 3 * 3 + 1, day=1)
        while start < query.end_exclusive:
            monthly = query.monthly_from is not None and start >= query.monthly_from
            end = (
                (start.replace(day=28) + timedelta(days=4)).replace(day=1)
                if monthly
                else (
                    date(start.year + 1, 1, 1)
                    if start.month == 10
                    else date(start.year, start.month + 3, 1)
                )
            )
            result.append(
                RequestChunk(
                    key=f"{len(result):06d}",
                    subject=(
                        f"{start.year}_{start.month:02d}_notes"
                        if monthly
                        else f"{start.year}q{(start.month - 1) // 3 + 1}"
                    ),
                    start=max(start, query.start),
                    end_exclusive=min(end, query.end_exclusive),
                )
            )
            start = end
        return result
    if isinstance(query, EquitySymbolsQuery):
        subjects = query.symbols
    elif isinstance(query, FredSelectionQuery):
        subjects = query.series_ids
    else:
        subjects = query.ciks
    result: list[RequestChunk] = []
    for subject in subjects:
        start = query.start
        while start < query.end_exclusive:
            end = query.end_exclusive
            if isinstance(query, (MassiveBarsQuery, AlpacaBarsQuery)) and (
                query.chunk_period == "month"
            ):
                next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
                end = min(end, next_month)
            if isinstance(query, IbkrBarsQuery):
                import exchange_calendars as xcals

                end = min(end, start + timedelta(days=1))
                if not xcals.get_calendar("XNYS").is_session(str(start)):
                    start = end
                    continue
            result.append(
                RequestChunk(
                    key=f"{len(result):06d}",
                    subject=subject,
                    start=start,
                    end_exclusive=end,
                )
            )
            start = end
    if not result:
        raise ValueError("请求范围没有可获取的交易日")
    return result


PROVIDER_CAPABILITIES: dict[str, dict[str, Any]] = {
    "tdx": {
        "name": "通达信原始日期整包",
        "description": "沪深京完整整包；混合产品的单位、币种和股票资格待核。",
        "data_kind": "market_snapshot",
        "markets": ["cn_market"],
        "frequencies": ["snapshot"],
        "credential": None,
        "transport": "official_archive",
        "research_ready": False,
        "supports_ingestion": False,
        "update_description": "qrs data collect-tdx --help",
    },
    "sse": {
        "name": "上交所证券目录与两融明细",
        "description": (
            "现行主板A股与科创板目录、按业务日完整分页的两融明细；"
            "历史成员和披露时刻尚未核实。"
        ),
        "data_kind": "security_master",
        "data_kinds": ["security_master", "market_snapshot"],
        "markets": ["cn_market"],
        "frequencies": ["snapshot", "1d"],
        "credential": None,
        "transport": "official_rest",
        "research_ready": False,
        "supports_ingestion": False,
        "update_description": (
            "qrs data collect-listing sse --help；qrs data collect-margin --help"
        ),
    },
    "szse": {
        "name": "深交所证券目录与两融明细",
        "description": ("现行目录和带日期的两融明细，融资余额按披露精度保留。"),
        "data_kind": "security_master",
        "data_kinds": ["security_master", "market_snapshot"],
        "markets": ["cn_equity", "cn_market"],
        "frequencies": ["snapshot", "1d"],
        "credential": None,
        "transport": "official_report",
        "research_ready": False,
        "supports_ingestion": False,
        "update_description": (
            "qrs data collect-listing szse --help；"
            "qrs data collect-margin --exchange szse --help"
        ),
    },
    "csi": {
        "name": "中证中国价格指数日线",
        "description": (
            "沪深300、中证500价格指数与未解释的原始估值字段；"
            "历史发布时间未知，仅供探索。"
        ),
        "data_kind": "index_bars",
        "markets": ["cn_index"],
        "frequencies": ["1d"],
        "credential": None,
        "transport": "official_rest",
        "research_ready": False,
        "supports_ingestion": False,
        "update_description": "qrs data collect-csi --help",
    },
    "tencent": {
        "name": "腾讯沪深京盘后宽度观察",
        "description": (
            "一次完整分页观察；拒绝移动页和统计字段冲突，不提供历史业务日期证据。"
        ),
        "data_kind": "market_snapshot",
        "markets": ["cn_equity"],
        "frequencies": ["snapshot"],
        "credential": None,
        "transport": "public_rest",
        "research_ready": False,
        "supports_ingestion": False,
        "update_description": "qrs data collect-breadth --help",
    },
    "deribit": {
        "name": "Deribit BTC 反向期权当前链",
        "description": "官方公共API完整当前合约、报价和反向永续；仅供单点决策核验。",
        "data_kind": "option_chain_snapshot",
        "markets": ["global_crypto"],
        "frequencies": [],
        "credential": None,
        "transport": "official_rest",
        "research_ready": False,
        "historical_vintages": False,
    },
    "ibkr": {
        "name": "IBKR 美国证券分钟来源",
        "description": "官方 TWS API 一分钟 TRADES 常规时段快照；研究资格待验收。",
        "data_kind": "equity_bars",
        "markets": ["us_equity"],
        "frequencies": ["1m"],
        "credential": "QRS_IBKR_PAPER_ACCOUNT",
        "transport": "official_tws_api",
        "research_ready": False,
        "historical_vintages": False,
    },
    "openbb_yfinance": {
        "name": "Yahoo Finance · OpenBB",
        "description": "OpenBB 双口径日线；完整日历审计后支持收盘可用假设研究。",
        "data_kind": "equity_bars",
        "markets": ["us_equity"],
        "frequencies": ["1d"],
        "credential": None,
        "transport": "openbb",
        "research_ready": True,
        "historical_vintages": False,
    },
    "massive": {
        "name": "Massive 美国股票行情与参考目录",
        "description": "原始小时、分钟与时点证券目录；按块续传，研究资格分别验收。",
        "data_kind": "equity_bars_and_reference",
        "markets": ["us_equity"],
        "frequencies": ["1m", "1h"],
        "credential": "MASSIVE_API_KEY",
        "transport": "official_rest",
        "supports_incremental_update": True,
        "update_description": "小时与分钟增量获取，核对窗口修订并发布完整新版本。",
        "research_ready": False,
        "historical_vintages": False,
    },
    "alpaca": {
        "name": "Alpaca 美国股票行情",
        "description": "显式 SIP 日线、分钟与 IEX 原始分钟预热；研究覆盖待验收。",
        "data_kind": "equity_bars",
        "markets": ["us_equity"],
        "frequencies": ["1d", "1m"],
        "credential": "ALPACA_API_KEY",
        "transport": "official_rest",
        "research_ready": False,
        "historical_vintages": False,
    },
    "fred": {
        "name": "FRED 宏观序列",
        "description": "官方历史表支持日期精度研究和增量更新；当前快照仅供检查。",
        "data_kind": "macro_series",
        "markets": [],
        "frequencies": [],
        "credential": "FRED_API_KEY",
        "transport": "openbb_or_explicit_official_rest",
        "research_ready": True,
        "supports_incremental_update": True,
        "update_description": (
            "官方历史表增量获取发布与修订窗口，默认回看 45 天，"
            "每 30 天全量核对；旧版本保留。"
        ),
        "historical_vintages": True,
    },
    "sec": {
        "name": "SEC 公司披露",
        "description": "披露、财务原文及逐申报SIC行业；研究须通过专用审计。",
        "data_kind": "financial_facts",
        "data_kinds": ["financial_facts", "company_filings", "industry_classification"],
        "markets": ["us_equity"],
        "frequencies": [],
        "credential": None,
        "transport": "openbb_or_explicit_official_sec",
        "research_ready": True,
        "historical_vintages": True,
        "supports_incremental_update": True,
        "update_description": (
            "财务档案完整核对目录与事实，新申报下载原文，旧版本独立保留。"
        ),
    },
}
