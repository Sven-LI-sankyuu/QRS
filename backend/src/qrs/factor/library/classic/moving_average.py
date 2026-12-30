"""计算价格相对移动平均线距离的趋势 Factor。"""

from __future__ import annotations

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)


class MovingAverageDistanceParameters(BaseModel):
    """校验移动平均观察窗口。"""

    model_config = ConfigDict(extra="forbid")

    window: int = Field(default=20, ge=2, le=504)


def moving_average_distance_series(prices: pd.Series, window: int) -> pd.Series:
    """计算价格相对同期简单移动平均线的距离。"""
    numeric = pd.to_numeric(prices, errors="raise")
    # 与只持有最后一个窗口的逐日策略使用同一求和次序。
    average = numeric.rolling(window, min_periods=window).apply(np.mean, raw=True)
    return numeric / average - 1.0


def compute_moving_average_distance(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """计算复权收盘价相对包含当日价格的滚动均线距离。"""
    parsed = MovingAverageDistanceParameters.model_validate(parameters.model_dump())
    values: dict[str, pd.DataFrame] = {}
    for symbol, frame in frames.items():
        normalized = validate_input_frame(frame, symbol, ["date", "close"])
        prices = pd.to_numeric(normalized["close"], errors="raise")
        if (prices <= 0).any():
            raise ValueError(
                f"Factor moving_average_distance 输入 {symbol} 含非正复权价格"
            )
        values[instrument_id_for_frame(frame, symbol)] = pd.DataFrame(
            {
                "date": normalized["date"],
                "value": moving_average_distance_series(prices, parsed.window),
            }
        )
    return build_factor_frame("moving_average_distance", values, context)
