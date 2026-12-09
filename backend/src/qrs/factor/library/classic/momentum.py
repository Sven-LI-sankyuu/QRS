"""计算可配置观察窗口与跳过窗口的区间动量 Factor。"""

from __future__ import annotations

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)


class MomentumFactorParameters(BaseModel):
    """校验区间动量的观察窗口和近期跳过窗口。"""

    model_config = ConfigDict(extra="forbid")

    lookback: int = Field(
        default=20,
        ge=2,
        le=504,
        description="信号回看的交易日数量，使用截至当前决策时刻可见的历史数据。",
    )
    skip_recent: int = Field(
        default=0,
        ge=0,
        le=63,
        description=(
            "动量计算跳过最近的交易日数；收益终点为当前日减此值，须小于 lookback。"
        ),
    )

    @model_validator(mode="after")
    def validate_windows(self) -> MomentumFactorParameters:
        """保证历史起点早于动量计算终点。"""
        if self.skip_recent >= self.lookback:
            raise ValueError("skip_recent 必须小于 lookback")
        return self


def momentum_series(
    prices: pd.Series, lookback: int, skip_recent: int = 0
) -> pd.Series:
    """计算可同时供 Factor 与 Strategy 使用的动量序列。"""
    endpoint = prices.shift(skip_recent)
    return endpoint / prices.shift(lookback) - 1.0


def compute_momentum_factor(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """使用复权收盘价计算区间收益率，预热期保留为空值。"""
    parsed = MomentumFactorParameters.model_validate(parameters.model_dump())
    values: dict[str, pd.DataFrame] = {}
    for symbol, frame in frames.items():
        normalized = validate_input_frame(frame, symbol, ["date", "close"])
        prices = pd.to_numeric(normalized["close"], errors="raise")
        if (prices <= 0).any():
            raise ValueError(f"Factor momentum 输入 {symbol} 含非正复权价格")
        value = momentum_series(prices, parsed.lookback, parsed.skip_recent)
        values[instrument_id_for_frame(frame, symbol)] = pd.DataFrame(
            {"date": normalized["date"], "value": value}
        )
    return build_factor_frame("price_momentum", values, context)
