"""定义行情来源、双边报价和完整一分钟行情的共享合同。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import Field, model_serializer, model_validator

from qrs.contracts import StrictModel

from .quote_schedule import QuoteRotationConfig


class MarketDataConfig(StrictModel):
    """冻结来源、订阅权限容量与验收口径。"""

    provider: Literal["alpaca", "ibkr"] = "alpaca"
    feed: Literal["iex", "sip", "realtime"] = "iex"
    max_symbols: int = Field(default=30, gt=0)
    validation_scope: Literal["engineering", "strategy"] = "engineering"
    minute_delivery_wait_seconds: float = Field(default=40, ge=0, le=120)

    quote_rotation: QuoteRotationConfig | None = None
    ibkr_stream_client_id: int | None = Field(default=None, gt=0, le=2**31 - 1)

    @model_serializer(mode="wrap")
    def preserve_legacy_identity(self, handler: Any) -> dict[str, Any]:
        """历史发布保持原行情配置摘要。"""
        result = handler(self)
        if self.quote_rotation is None:
            result.pop("quote_rotation", None)
        if self.ibkr_stream_client_id is None:
            result.pop("ibkr_stream_client_id", None)
        return result

    @model_validator(mode="after")
    def compatible_source(self) -> MarketDataConfig:
        """拒绝混用服务与权限标签，IEX 仅允许工程验收。"""
        if (self.provider == "ibkr") != (self.feed == "realtime"):
            raise ValueError("IBKR 使用 realtime；Alpaca 使用 iex 或 sip")
        if self.quote_rotation is not None and self.provider != "ibkr":
            raise ValueError("当前接入分离报价和成交线的运行器来源为 IBKR")
        if self.ibkr_stream_client_id is not None and self.quote_rotation is None:
            raise ValueError("独立行情客户号需要配置只读报价轮巡")
        if self.feed == "iex" and self.validation_scope == "strategy":
            raise ValueError("IEX 不能声明与全市场回测口径等价")
        return self

    @property
    def coverage(self) -> str:
        """返回可审计的行情覆盖范围。"""
        return {
            "iex": "single_venue_iex",
            "sip": "us_consolidated",
            "realtime": "broker_entitled",
        }[self.feed]


class MarketQuote(StrictModel):
    """保存双边报价及独立的来源、市场和接收时刻。"""

    instrument_id: str
    bid: float = Field(gt=0, allow_inf_nan=False)
    ask: float = Field(gt=0, allow_inf_nan=False)
    bid_lots: int | None = Field(default=None, strict=True, gt=0)
    ask_lots: int | None = Field(default=None, strict=True, gt=0)
    exchange_stamp: str | None = None
    market_at: datetime
    timestamp_semantics: Literal["exchange", "local_receipt"] = "exchange"
    received_at: datetime
    provider: str
    feed: str
    coverage: str

    @model_validator(mode="after")
    def valid_quote(self) -> MarketQuote:
        """拒绝无时区、倒挂和未来报价。"""
        if (self.bid_lots is None) != (self.ask_lots is None):
            raise ValueError("双边报价手数必须同时提供")
        if self.market_at.tzinfo is None or self.received_at.tzinfo is None:
            raise ValueError("报价时间必须带时区")
        if self.bid > self.ask or self.market_at > self.received_at + timedelta(
            seconds=1
        ):
            raise ValueError("报价倒挂或市场时刻在未来")
        return self


class MarketMinute(StrictModel):
    """保存原始价格的一分钟 OHLCV，历史调整口径须在预热阶段统一。"""

    instrument_id: str
    started_at: datetime
    ended_at: datetime
    received_at: datetime
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)
    turnover: float = Field(ge=0)
    transactions: int = Field(default=0, ge=0)
    provider: str
    feed: str
    coverage: str
    revision: bool = False

    @model_validator(mode="after")
    def valid_bar(self) -> MarketMinute:
        """校验分钟边界和 OHLC 关系，拒绝尚未结束的 Bar。"""
        if any(
            value.tzinfo is None
            for value in (self.started_at, self.ended_at, self.received_at)
        ):
            raise ValueError("分钟时间必须带时区")
        if (
            self.ended_at - self.started_at != timedelta(minutes=1)
            or self.started_at.second
            or self.started_at.microsecond
        ):
            raise ValueError("分钟边界无效")
        if (
            not self.low
            <= min(self.open, self.close)
            <= max(self.open, self.close)
            <= self.high
        ):
            raise ValueError("分钟 OHLC 关系无效")
        if self.received_at < self.ended_at:
            raise ValueError("分钟尚未结束")
        return self
