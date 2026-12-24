"""定义数据形态与用途资格，历史名称只在读取边界归一，新发布严格校验。"""

from enum import StrEnum


class DataKind(StrEnum):
    """表达数据自身的形态，策略身份由血缘和冻结合同保存。"""

    EQUITY_BARS = "equity_bars"
    INDEX_BARS = "index_bars"
    MARKET_SNAPSHOT = "market_snapshot"
    COMMODITY_BARS = "commodity_bars"
    BENCHMARK_SERIES = "benchmark_series"
    MACRO_SERIES = "macro_series"
    COMPANY_FILINGS = "company_filings"
    FINANCIAL_FACTS = "financial_facts"
    FACTOR_VALUES = "factor_values"
    SECURITY_MASTER = "security_master"
    TICKER_DETAILS = "historical_ticker_details"
    INDUSTRY = "industry_classification"
    NEWS = "equity_news_events"
    OPTIONS = "option_chain_snapshot"
    CROSS_FREQUENCY = "cross_frequency_bars"
    DISCOVERY = "equity_daily_discovery"


class Eligibility(StrEnum):
    """与审计结论独立记录允许的数据用途。"""

    NONE = "none"
    EXPLORATION = "exploration"
    RESEARCH = "research"


def read_data_kind(value: str) -> DataKind:
    """校验现行数据形态，未知值明确拒绝。"""
    return DataKind(value)
