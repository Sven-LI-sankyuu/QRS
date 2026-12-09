"""标的、行情订阅及月份期货的严格合同。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import (
    Field,
    field_validator,
    model_validator,
)

from qrs.contracts import StrictModel


class FuturesContractRequest(StrictModel):
    """冻结研究序列到可订阅月份的映射；具体合约由券商返回核验。"""

    research_series_id: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    exchange: str = Field(min_length=1)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    contract_month: str = Field(pattern=r"^\d{6}(\d{2})?$")
    multiplier: float = Field(gt=0)
    con_id: int | None = Field(default=None, gt=0)

    @field_validator("exchange")
    @classmethod
    def require_futures_exchange(cls, value: str) -> str:
        """具体期货合约必须声明实际交易所。"""
        if value == "SMART":
            raise ValueError("期货必须显式指定实际交易所")
        return value


class QuoteInstrument(StrictModel):
    """标识已解析的报价合约，适用于只读取行情的证券和现汇。"""

    instrument_id: str = Field(min_length=1)
    con_id: int = Field(gt=0)
    symbol: str = Field(min_length=1)


class InstrumentSubscription(QuoteInstrument):
    """描述策略要求账户运行时持续订阅的 IBKR 合约。"""

    exchange: str = Field(default="SMART", min_length=1)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    bar_interval_seconds: Literal[60] = 60
    sec_type: Literal["STK", "FUT"] = "STK"
    multiplier: float = Field(default=1, gt=0)
    contract_month: str | None = Field(default=None, pattern=r"^\d{6}(\d{2})?$")
    min_tick: float | None = Field(default=None, gt=0)
    time_zone: str | None = None
    trading_hours: str | None = None
    liquid_hours: str | None = None
    research_series_id: str | None = None
    source: str | None = None
    source_at: datetime | None = None

    @model_validator(mode="after")
    def validate_futures_identity(self) -> InstrumentSubscription:
        """期货必须保存独立月份、乘数、时段及真实资格查询来源。"""
        if self.sec_type == "FUT":
            fields = (
                self.contract_month,
                self.min_tick,
                self.time_zone,
                self.trading_hours,
                self.research_series_id,
                self.source,
                self.source_at,
            )
            if any(value is None or value == "" for value in fields):
                raise ValueError("期货合约缺少月份、价格阶梯、时段或核验来源")
            if self.exchange == "SMART" or "multiplier" not in self.model_fields_set:
                raise ValueError("期货必须声明交易所和核验后的乘数")
            if self.source_at.tzinfo is None:
                raise ValueError("合约核验时刻必须带时区")
        elif self.multiplier != 1 or self.contract_month is not None:
            raise ValueError("股票订阅不接受期货乘数或月份")
        return self
