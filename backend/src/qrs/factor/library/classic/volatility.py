"""计算日收益率滚动年化波动率 Factor。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)


class VolatilityFactorParameters(BaseModel):
    """校验波动率窗口和年化日数。"""

    model_config = ConfigDict(extra="forbid")

    window: int = Field(
        default=20,
        ge=2,
        le=504,
        description="滚动统计的交易日窗口长度，必须满足完整窗口后才输出信号。",
    )
    annualization_days: int = Field(
        default=252,
        ge=1,
        le=366,
        description="将日收益标准差转换为年化波动率时使用的每年交易日数。",
    )


def volatility_series(
    prices: pd.Series, window: int, annualization_days: int = 252
) -> pd.Series:
    """计算简单收益率的滚动样本标准差并年化。"""
    returns = pd.to_numeric(prices, errors="raise").pct_change(fill_method=None)
    # 每窗独立求值，避免滑出窗口的浮点余差改变并列及逐日复算。
    value = returns.rolling(window, min_periods=window).apply(
        np.std, raw=True, kwargs={"ddof": 1}
    )
    return value * math.sqrt(annualization_days)


def compute_volatility_factor(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """使用复权收盘价简单收益率计算样本标准差并年化。"""
    parsed = VolatilityFactorParameters.model_validate(parameters.model_dump())
    values: dict[str, pd.DataFrame] = {}
    for symbol, frame in frames.items():
        normalized = validate_input_frame(frame, symbol, ["date", "close"])
        prices = pd.to_numeric(normalized["close"], errors="raise")
        if (prices <= 0).any():
            raise ValueError(f"Factor rolling_volatility 输入 {symbol} 含非正复权价格")
        values[instrument_id_for_frame(frame, symbol)] = pd.DataFrame(
            {
                "date": normalized["date"],
                "value": volatility_series(
                    prices, parsed.window, parsed.annualization_days
                ),
            }
        )
    return build_factor_frame("rolling_volatility", values, context)
