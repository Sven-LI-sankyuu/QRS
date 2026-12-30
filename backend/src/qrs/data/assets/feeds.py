"""定义稳定的标准数据源及可重建索引，原始供应商快照继续按旧身份保留。

目录集中表达供应商、主题、频率与时间口径；分区版本和历史只读基线共用索引。
网页只读索引，登记与基线导入由显式 CLI 或数据发布端执行。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from qrs.config import Settings, get_settings
from qrs.data.sources.crypto.binance.definition import binance_feeds


class DataFeedDefinition(BaseModel):
    """冻结一个标准源的语义，避免不同供应商和价格口径被混并。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    feed_id: str
    name: str
    provider: str
    topic: str
    data_kind: str
    frequency: str
    price_adjustment: str
    time_basis: str
    update_mode: Literal["scheduled", "manual"] = "manual"
    schedule: str = "manual"
    schedule_timezone: str | None = None
    partition_granularity: Literal["year", "month"] = "year"
    currency: str = "USD"
    calendar: str = "XNYS"
    timezone: str = "America/New_York"
    market_data_feed: Literal["sip", "iex"] | None = None
    depends_on: tuple[str, ...] = ()
    key_columns: tuple[str, ...] = ("symbol", "timestamp")
    field_units: dict[str, str] | None = None
    security_type: str | None = None
    price_definition: str | None = None

    @field_validator("schedule")
    @classmethod
    def valid_schedule(cls, value: str) -> str:
        """登记时验证完整调度语法，运行配置不改变数据业务口径。"""
        from qrs.data.pipelines.feed_schedule import validate_schedule_rule

        validate_schedule_rule(value)
        return value

    @field_validator("feed_id")
    @classmethod
    def stable_identity(cls, value: str) -> str:
        """核验稳定身份的格式，排除日期、标的数量和临时验收标识。"""
        if not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z0-9_]+){1,3}", value):
            raise ValueError("feed_id 必须为供应商、主题及可选频率与口径")
        if re.search(
            r"\d{4,}|warmup|acceptance|pilot|october|top\d+|mag\d+",
            value,
        ):
            raise ValueError("feed_id 禁止包含策略、日期、标的数量或验收名称")
        return value

    def contract(self) -> dict:
        """返回每批合并必须完整相等的业务口径。"""
        return self.model_dump(
            mode="json",
            exclude={
                "name",
                "update_mode",
                "schedule",
                "schedule_timezone",
                "depends_on",
            },
            exclude_none=True,
        )

    @property
    def scheduling_timezone(self) -> str:
        """调度时区独立于行情时间口径，不改变既有不可变数据合同。"""
        return self.schedule_timezone or self.timezone


def _definition(feed_id: str, name: str, provider: str, topic: str, **values):
    """用明确默认值建立标准源，特殊时间与市场必须显式覆盖。"""
    if provider == "alpaca":
        values.setdefault("market_data_feed", "sip")
    return DataFeedDefinition(
        feed_id=feed_id,
        name=name,
        provider=provider,
        topic=topic,
        data_kind=values.pop("data_kind", "equity_bars"),
        frequency=values.pop("frequency", "1d"),
        price_adjustment=values.pop("price_adjustment", "none"),
        time_basis=values.pop("time_basis", "session_date"),
        **values,
    )


DEFINITIONS = (
    _definition(
        "szse.cn_margin.1d.report",
        "深交所 · 融资融券每日明细（披露精度）",
        "szse",
        "cn_margin",
        data_kind="market_snapshot",
        time_basis="report_date",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
        security_type="unclassified_margin_eligible_products",
        field_units={
            "financing_balance": "CNY",
            "financing_purchase_amount": "CNY",
            "securities_lending_balance_amount": "CNY",
            "margin_balance": "CNY",
            "source_securities_lending_quantity": "shares_or_units",
            "source_securities_lending_sold_quantity": "shares_or_units",
            "financing_balance_resolution": "CNY",
        },
    ),
    _definition(
        "sse.cn_margin.1d.report",
        "上交所 · 融资融券每日明细",
        "sse",
        "cn_margin",
        data_kind="market_snapshot",
        frequency="1d",
        price_adjustment="none",
        time_basis="report_date",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
        security_type="unclassified_margin_eligible_products",
        field_units={
            "financing_balance": "CNY",
            "financing_purchase_amount": "CNY",
            "financing_repayment_amount": "CNY",
            "securities_lending_balance_amount": "CNY",
            "source_securities_lending_quantity": "unverified_per_security_type",
            "source_securities_lending_sold_quantity": "unverified_per_security_type",
            "source_securities_lending_repaid_quantity": "unverified_per_security_type",
        },
    ),
    _definition(
        "tdx.cn_daily_package.snapshot",
        "通达信 · 沪深京原始日期整包",
        "tdx",
        "cn_daily_package",
        data_kind="market_snapshot",
        frequency="snapshot",
        price_adjustment="none",
        time_basis="report_date",
        currency="per_record",
        calendar="XSHG",
        timezone="Asia/Shanghai",
        security_type="unclassified_vendor_products",
        price_definition="unverified_reported_values",
        field_units={
            "source_quantity": "unverified_per_product",
            "source_amount": "unverified_per_product",
        },
    ),
    _definition(
        "sse.cn_stock_listing.snapshot",
        "上交所 · 现行A股与科创板目录",
        "sse",
        "cn_stock_listing",
        data_kind="security_master",
        frequency="snapshot",
        price_adjustment="none",
        time_basis="collection_interval",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
        security_type="official_main_and_star_listing_scope",
        field_units={"listing_date": "exchange_calendar_date"},
    ),
    _definition(
        "szse.cn_stock_listing.snapshot",
        "深交所 · 现行A股目录",
        "szse",
        "cn_stock_listing",
        data_kind="security_master",
        frequency="snapshot",
        price_adjustment="none",
        time_basis="collection_interval",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
        security_type="official_a_share_listing_scope",
        field_units={"listing_date": "exchange_calendar_date"},
    ),
    _definition(
        "csi.cn_index.1d.price",
        "中证 · 中国价格指数日线",
        "csi",
        "cn_index",
        data_kind="index_bars",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
        time_basis="session_close",
        security_type="index",
        price_definition="price_index",
        field_units={
            "open": "index_points",
            "high": "index_points",
            "low": "index_points",
            "close": "index_points",
            "volume": "source_unverified",
            "source_trading_value": "source_unverified",
            "source_peg": "definition_unverified",
        },
    ),
    _definition(
        "tencent.cn_breadth.snapshot",
        "腾讯 · 沪深京盘后宽度快照",
        "tencent",
        "cn_breadth",
        data_kind="market_snapshot",
        frequency="snapshot",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
        time_basis="collection_interval",
        security_type="a_share",
        price_definition="unadjusted_snapshot",
        field_units={"close": "CNY", "change": "CNY", "reference_price": "CNY"},
    ),
    _definition(
        "yahoo.us_equity.1d.adj",
        "Yahoo · 美股日线（复权）",
        "yahoo_finance",
        "us_equity",
        price_adjustment="total_return",
    ),
    _definition(
        "market_watch.cn.1d",
        "看盘与基准 · A 股核心日线",
        "yahoo_finance",
        "cn_core",
        price_adjustment="source_ohlc_adjclose",
        update_mode="scheduled",
        schedule="daily_post_close:XSHG:30",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
    ),
    _definition(
        "eastmoney.cn_core.1d",
        "东方财富 · A 股看盘核心日线",
        "eastmoney",
        "cn_core",
        price_adjustment="source_ohlc_adjclose",
        update_mode="scheduled",
        schedule="daily_post_close:XSHG:30",
        currency="CNY",
        calendar="XSHG",
        timezone="Asia/Shanghai",
    ),
    _definition(
        "market_watch.us.1d",
        "看盘与基准 · 美股核心日线",
        "yahoo_finance",
        "us_core",
        price_adjustment="source_ohlc_adjclose",
        update_mode="scheduled",
        schedule="daily_post_close:XNYS:60",
    ),
    _definition(
        "market_watch.commodities.1d",
        "看盘与基准 · 大宗商品日线",
        "yahoo_finance",
        "commodity_core",
        data_kind="commodity_bars",
        price_adjustment="continuous_contract",
        update_mode="scheduled",
        schedule="daily_post_close:CMES:90",
        schedule_timezone="America/Chicago",
        currency="per_record",
        calendar="CMES",
    ),
    _definition(
        "benchmark.global_core.1d",
        "看盘与基准 · 全球核心基准",
        "yahoo_finance",
        "global_core",
        data_kind="benchmark_series",
        price_adjustment="adjusted_close_only",
        update_mode="scheduled",
        schedule="daily_post_close:24/7",
        schedule_timezone="America/New_York",
        currency="per_record",
        calendar="per_record",
        timezone="UTC",
    ),
    _definition(
        "alpaca.us_equity.1d.raw",
        "Alpaca · 美股日线（原始）",
        "alpaca",
        "us_equity",
        depends_on=("massive.us_security_master.1d",),
        price_adjustment="raw",
        time_basis="bar_start",
    ),
    _definition(
        "alpaca.us_equity.1d.split",
        "Alpaca · 美股日线（拆股调整）",
        "alpaca",
        "us_equity",
        price_adjustment="split",
        time_basis="bar_start",
    ),
    _definition(
        "alpaca.us_equity.1m.raw",
        "Alpaca · 美股分钟线（全市场原始）",
        "alpaca",
        "us_equity",
        frequency="1m",
        price_adjustment="raw",
        time_basis="bar_start",
        partition_granularity="month",
    ),
    _definition(
        "alpaca.us_equity.1m.split",
        "Alpaca · 美股分钟线（全市场拆股调整）",
        "alpaca",
        "us_equity",
        frequency="1m",
        price_adjustment="split",
        time_basis="bar_start",
        partition_granularity="month",
    ),
    _definition(
        "alpaca.us_equity.1m.raw_iex",
        "Alpaca · 美股分钟线（IEX 原始）",
        "alpaca",
        "us_equity",
        frequency="1m",
        price_adjustment="raw",
        time_basis="bar_start",
        partition_granularity="month",
        market_data_feed="iex",
    ),
    _definition(
        "massive.us_security_master.1d",
        "Massive · 美股证券主档",
        "massive",
        "us_security_master",
        data_kind="security_master",
        update_mode="scheduled",
        schedule="daily_pre_open:XNYS",
        time_basis="reference_date",
        currency="per_record",
    ),
    _definition(
        "sec.us_industry_sic",
        "SEC · 美股行业分类（SIC）",
        "sec",
        "us_industry_sic",
        data_kind="industry_classification",
        frequency="event",
        time_basis="available_at",
        key_columns=("symbol", "timestamp", "record_id"),
    ),
    _definition(
        "sec.us_financial_facts",
        "SEC · 美股财务事实",
        "sec",
        "us_financial_facts",
        data_kind="financial_facts",
        frequency="event",
        time_basis="available_at",
        key_columns=("symbol", "timestamp", "record_id"),
    ),
    _definition(
        "fred.us_macro",
        "FRED · 美国宏观序列",
        "fred",
        "us_macro",
        data_kind="macro_series",
        frequency="event",
        time_basis="observation_date",
        calendar="24/7",
        timezone="America/Chicago",
        currency="per_record",
        key_columns=("symbol", "timestamp", "record_id"),
    ),
    _definition(
        "ibkr.market_bars.1m",
        "IBKR · 券商分钟行情",
        "ibkr",
        "market_bars",
        frequency="1m",
        price_adjustment="ibkr_trades_split_adjusted",
        time_basis="bar_start",
        partition_granularity="month",
    ),
    _definition(
        "deribit.btc_options.snapshot",
        "Deribit · BTC 期权链快照",
        "deribit",
        "btc_options",
        data_kind="option_chain_snapshot",
        frequency="snapshot",
        time_basis="observed_at",
        calendar="24/7",
        timezone="UTC",
        currency="BTC",
    ),
)
DEFINITIONS += (
    _definition(
        "demo.us_equity.1d.raw",
        "离线演示 · 合成股票日线",
        "demo",
        "us_equity",
        price_adjustment="raw",
    ),
    _definition(
        "demo.us_benchmark.1d",
        "离线演示 · 合成基准",
        "demo",
        "us_benchmark",
        price_adjustment="raw",
    ),
    _definition(
        "demo.us_financial_facts",
        "离线演示 · 延迟披露财务",
        "demo",
        "us_financial_facts",
        data_kind="financial_facts",
        frequency="event",
        time_basis="available_at",
        key_columns=("symbol", "timestamp", "record_id"),
    ),
    _definition(
        "demo.us_industry",
        "离线演示 · 历史行业标签",
        "demo",
        "us_industry",
        data_kind="industry_classification",
        frequency="event",
        time_basis="available_at",
        key_columns=("symbol", "timestamp", "record_id"),
    ),
)

DEFINITIONS += binance_feeds(DataFeedDefinition)
FEEDS = {item.feed_id: item for item in DEFINITIONS}
for _provider in ("demo", "alpaca"):
    _feed = _definition(
        f"{_provider}.us_equity.10m.raw",
        f"{_provider} · 10分钟完整行情",
        _provider,
        "us_equity",
        frequency="10m",
        price_adjustment="raw",
        time_basis="bar_start",
        partition_granularity="month",
    )
    FEEDS[_feed.feed_id] = _feed
    DEFINITIONS += (_feed,)
PIPELINE_FEEDS = {
    "cn": "eastmoney.cn_core.1d",
    "us": "market_watch.us.1d",
    "commodities": "market_watch.commodities.1d",
    "benchmark": "benchmark.global_core.1d",
}


def workspace_feeds(settings: Settings) -> tuple[DataFeedDefinition, ...]:
    """加载工作区自有定义，名称必须与文件相符，内置口径不能被覆盖。"""
    definitions = []
    for path in sorted((settings.config_root / "data/feeds").glob("*.json")):
        definition = DataFeedDefinition.model_validate_json(path.read_bytes())
        if path.stem != definition.feed_id or definition.feed_id in FEEDS:
            raise ValueError(f"工作区标准源身份冲突：{path.name}")
        definitions.append(definition)
    return (*DEFINITIONS, *definitions)


def get_feed(feed_id: str, settings: Settings | None = None) -> DataFeedDefinition:
    """按稳定身份读取内置或当前工作区显式发布的合同。"""
    if feed_id in FEEDS:
        return FEEDS[feed_id]
    for definition in workspace_feeds(settings or get_settings()):
        if definition.feed_id == feed_id:
            return definition
    raise ValueError(f"标准数据源未登记：{feed_id}")


def initialize_feed_tables(connection: sqlite3.Connection) -> None:
    """只建立可重建索引，不移动或批改任何历史来源原件。"""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS data_feeds (
            feed_id TEXT PRIMARY KEY, definition_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS feed_revisions (
            feed_id TEXT NOT NULL, revision TEXT NOT NULL,
            parent_revision TEXT, start TEXT, end_exclusive TEXT,
            subject_count INTEGER NOT NULL, row_count INTEGER NOT NULL,
            audit_state TEXT NOT NULL, eligibility TEXT NOT NULL,
            merge_summary_json TEXT NOT NULL, created_at TEXT NOT NULL,
            storage_kind TEXT NOT NULL, path TEXT NOT NULL,
            source_refs_json TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
            authorization_scope TEXT,
            PRIMARY KEY(feed_id, revision)
        );
        CREATE INDEX IF NOT EXISTS idx_feed_revisions_latest
            ON feed_revisions(feed_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS feed_coverage (
            feed_id TEXT NOT NULL, revision TEXT NOT NULL,
            manifest_sha256 TEXT NOT NULL,
            header TEXT NOT NULL, checksum TEXT NOT NULL,
            PRIMARY KEY (feed_id,revision)
        );
        CREATE TABLE IF NOT EXISTS feed_subjects (
            feed_id TEXT NOT NULL, revision TEXT NOT NULL, symbol TEXT NOT NULL,
            first TEXT, last TEXT,
            PRIMARY KEY(feed_id,revision,symbol)
        );
        CREATE INDEX IF NOT EXISTS idx_feed_subjects_symbol
            ON feed_subjects(symbol,feed_id,revision);
        """
    )
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(feed_revisions)")
    }
    if "authorization_scope" not in columns:
        connection.execute(
            "ALTER TABLE feed_revisions ADD COLUMN authorization_scope TEXT"
        )


def register_feed_definitions(registry) -> None:
    """显式初始化时登记定义，禁止已登记语义被代码更新静默覆盖。"""
    with registry._connect() as connection:
        for definition in workspace_feeds(registry.settings):
            value = definition.model_dump_json()
            old = connection.execute(
                "SELECT definition_json FROM data_feeds WHERE feed_id=?",
                (definition.feed_id,),
            ).fetchone()
            if (
                old
                and DataFeedDefinition.model_validate_json(old[0]).contract()
                != definition.contract()
            ):
                raise ValueError(f"标准数据源口径发生变化：{definition.feed_id}")
            connection.execute(
                "INSERT INTO data_feeds VALUES(?,?) ON CONFLICT(feed_id) "
                "DO UPDATE SET definition_json=excluded.definition_json",
                (definition.feed_id, value),
            )


def feed_enabled(registry) -> bool:
    """只有显式初始化后的工作区才接管新采集的合并流程。"""
    return bool(registry._rows("SELECT feed_id FROM data_feeds LIMIT 1"))


def pipeline_feed_id(
    pipeline_id: str, source_id: str | None = None, settings: Settings | None = None
) -> str:
    """按明确供应商选择 A 股口径，旧 Yahoo 与新东方财富保持独立版本。"""
    if pipeline_id == "cn" and source_id == "yahoo_finance":
        return "market_watch.cn.1d"
    if pipeline_id == "cn" and source_id == "csi":
        return "csi.cn_index.1d.price"
    return get_feed(PIPELINE_FEEDS.get(pipeline_id, pipeline_id), settings).feed_id
