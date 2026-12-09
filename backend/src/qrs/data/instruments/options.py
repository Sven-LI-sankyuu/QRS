"""提供欧洲期权的显式远期定价和 BTC 结算基础计算。

给定现货、远期、期限、隐含波动率和贴现率，计算 Black-76 美元价值及风险。
美元 Delta 假设远期／现货比例在局部价格变动中保持不变；该假设由调用方声明。
这些函数只计算单点价格和敏感度，不产生回测账户或成交事实。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import erfc, exp, isfinite, log, pi, sqrt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


@dataclass(frozen=True)
class OptionRisk:
    """保存每一 BTC 名义的美元价格和风险，Vega 对十进制波动率求导。"""

    value_usd: float
    delta_usd: float
    forward_delta: float
    vega_usd: float
    gamma_usd: float


def black76_risk(
    spot: float,
    forward: float,
    strike: float,
    years: float,
    volatility: float,
    rate: float,
    option_type: Literal["call", "put"],
) -> OptionRisk:
    """按固定远期基差比例计算价值和局部风险，拒绝到期及非法输入。"""
    if not all(
        isfinite(x) and x > 0 for x in (spot, forward, strike, years, volatility)
    ) or not isfinite(rate):
        raise ValueError("期权定价需要有限正价格、期限和波动率，以及有限贴现率")
    if option_type not in {"call", "put"}:
        raise ValueError("期权类型必须为 call 或 put")
    scale = volatility * sqrt(years)
    d1 = log(forward / strike) / scale + scale / 2
    d2 = d1 - scale
    density = exp(-d1 * d1 / 2) / sqrt(2 * pi)
    discount = exp(-rate * years)
    sign = 1 if option_type == "call" else -1
    n1 = erfc(-sign * d1 / sqrt(2)) / 2
    n2 = erfc(-sign * d2 / sqrt(2)) / 2
    forward_delta = discount * sign * n1
    return OptionRisk(
        value_usd=discount * sign * (forward * n1 - strike * n2),
        delta_usd=forward_delta * forward / spot,
        forward_delta=forward_delta,
        vega_usd=discount * forward * density * sqrt(years),
        gamma_usd=discount * forward * density / (spot * spot * scale),
    )


def inverse_pnl_btc(notional_usd: float, entry: float, exit: float) -> float:
    """计算带方向的反向合约 BTC 盈亏，正名义表示做多。"""
    if not isfinite(notional_usd) or not all(
        isfinite(x) and x > 0 for x in (entry, exit)
    ):
        raise ValueError("反向合约需要有限名义和有限正成交价格")
    return notional_usd * (1 / entry - 1 / exit)


def inverse_option_risk(
    spot: float,
    forward: float,
    strike: float,
    years: float,
    volatility: float,
    rate: float,
    option_type: Literal["call", "put"],
) -> OptionRisk:
    """按Deribit远期换算约定计算反向期权风险，BTC理论价值为Black价值除远期。

    美元现值为现货乘BTC价值；固定远期／现货比例时，其Delta为远期Delta，
    Vega为Black美元Vega乘现货／远期。此换算保留实际BTC报价的定价口径。
    """
    risk = black76_risk(spot, forward, strike, years, volatility, rate, option_type)
    ratio = spot / forward
    return OptionRisk(
        value_usd=risk.value_usd * ratio,
        delta_usd=risk.forward_delta,
        forward_delta=risk.forward_delta,
        vega_usd=risk.vega_usd * ratio,
        gamma_usd=risk.gamma_usd * ratio,
    )


def option_settlement_btc(
    strike: float, delivery_price: float, option_type: Literal["call", "put"]
) -> float:
    """按官方交割价计算一 BTC 名义的到期结算值，交割价由外部事实提供。"""
    if not all(isfinite(x) and x > 0 for x in (strike, delivery_price)):
        raise ValueError("行权价和交割价格必须为有限正数")
    if option_type not in {"call", "put"}:
        raise ValueError("期权类型必须为 call 或 put")
    sign = 1 if option_type == "call" else -1
    return max(sign * (delivery_price - strike), 0) / delivery_price


class OptionQuote(BaseModel):
    """保存一 BTC 名义反向期权报价；波动率及利率使用十进制。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    instrument_name: str = Field(min_length=1)
    option_type: Literal["call", "put"]
    expiration: datetime
    observed_at: datetime
    available_at: datetime
    strike: float = Field(gt=0)
    forward_usd: float = Field(gt=0)
    mark_btc: float = Field(ge=0)
    bid_btc: float | None = Field(default=None, ge=0)
    ask_btc: float | None = Field(default=None, ge=0)
    iv: float | None = Field(default=None, gt=0)
    rate: float
    quantity_step: float = Field(gt=0)

    @model_validator(mode="after")
    def check_quote(self) -> OptionQuote:
        """报价时间须带时区，买卖报价存在时须保持顺序。"""
        if any(
            x.tzinfo is None
            for x in (self.expiration, self.observed_at, self.available_at)
        ):
            raise ValueError("期权时间必须包含时区")
        if self.available_at < self.observed_at:
            raise ValueError("报价可用时间不能早于观察时间")
        if (
            self.bid_btc is not None
            and self.ask_btc is not None
            and self.bid_btc > self.ask_btc
        ):
            raise ValueError("期权买价高于卖价")
        return self


class OptionDelivery(BaseModel):
    """保存真实交割事实及每BTC名义的实际交割费，交割价格须由来源提供。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    instrument_name: str = Field(min_length=1)
    option_type: Literal["call", "put"]
    strike: float = Field(gt=0)
    expiration: datetime
    observed_at: datetime
    available_at: datetime
    delivery_price_usd: float = Field(gt=0)
    fee_btc_per_unit: float = Field(ge=0)
    quantity_step: float = Field(gt=0)

    @model_validator(mode="after")
    def check_delivery(self) -> OptionDelivery:
        """交割只能在到期后观察，所有时间须带时区，不能提前可知。"""
        if any(
            x.tzinfo is None
            for x in (self.expiration, self.observed_at, self.available_at)
        ):
            raise ValueError("交割时间必须包含时区")
        if not self.expiration <= self.observed_at <= self.available_at:
            raise ValueError("交割时间顺序非法")
        return self


class ChainSnapshot(BaseModel):
    """保存单次来源快照和反向永续报价；不假设真实可成交数量。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    observed_at: datetime
    available_at: datetime
    spot_usd: float = Field(gt=0)
    hedge_mark_usd: float = Field(gt=0)
    hedge_bid_usd: float = Field(gt=0)
    hedge_ask_usd: float = Field(gt=0)
    hedge_step_usd: float = Field(gt=0)
    options: list[OptionQuote] = Field(min_length=1)
    deliveries: list[OptionDelivery] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_snapshot(self) -> ChainSnapshot:
        """验证永续时间、价格顺序和全链唯一身份。"""
        if self.observed_at.tzinfo is None or self.available_at.tzinfo is None:
            raise ValueError("永续报价时间必须包含时区")
        if (
            self.available_at < self.observed_at
            or self.hedge_bid_usd > self.hedge_ask_usd
        ):
            raise ValueError("永续报价时间或买卖价顺序非法")
        if len({x.instrument_name for x in self.options}) != len(self.options):
            raise ValueError("期权链包含重复合约")
        if len({(x.expiration, x.strike, x.option_type) for x in self.options}) != len(
            self.options
        ):
            raise ValueError("期权链包含重复到期日、行权价和类型")
        if len({x.instrument_name for x in self.deliveries}) != len(self.deliveries):
            raise ValueError("交割事实包含重复合约")
        return self
