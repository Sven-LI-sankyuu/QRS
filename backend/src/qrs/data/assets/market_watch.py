"""声明各市场收盘观察的数据源、交易日历及发布合同。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from qrs.notifications.reports import (
    ReportContent,
)


class WatchMarket(StrEnum):
    """网页、命令行与后台维护共用的市场标识。"""

    CN = "cn"
    US = "us"
    COMMODITIES = "commodities"


MarketId = Literal["cn_equity", "us_equity", "commodity_futures"]


@dataclass(frozen=True)
class WatchDefinition:
    """绑定正式数据集、观察目录与交易日历。"""

    dataset: str
    storage_key: MarketId
    calendar: str
    timezone: str
    currency: str
    title: str


MARKETS = {
    WatchMarket.CN: WatchDefinition(
        "cn-market-watch-1d",
        "cn_equity",
        "XSHG",
        "Asia/Shanghai",
        "CNY",
        "A 股指数与基金代理收盘总结",
    ),
    WatchMarket.US: WatchDefinition(
        "us-market-watch-1d",
        "us_equity",
        "XNYS",
        "America/New_York",
        "USD",
        "美股指数收盘",
    ),
    WatchMarket.COMMODITIES: WatchDefinition(
        "commodity-market-watch-1d",
        "commodity_futures",
        "CMES",
        "America/New_York",
        "USD",
        "大宗商品期货收盘",
    ),
}


class MarketWatchSnapshot(BaseModel):
    """保存收盘摘要、行情口径、正式来源身份及渠道共用报告。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal["1.0"] = "1.0"
    market: MarketId = "cn_equity"
    session_date: str
    previous_session: str
    generated_at: str
    source: dict[str, str]
    summary: str
    coverage: list[str]
    items: list[dict[str, Any]]
    history: list[dict[str, Any]]
    report: ReportContent
    presentation: dict[str, Any] = Field(default_factory=dict)
