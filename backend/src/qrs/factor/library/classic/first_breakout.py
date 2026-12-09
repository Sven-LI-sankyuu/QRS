"""定义行情首次向上突破事件及其完整观察状态。"""

from __future__ import annotations

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from qrs.data.assets.factor_frame import FactorStatus, validate_factor_frame
from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)

FACTOR_ID = "first_breakout"


class ParameterModel(BaseModel):
    """冻结突破观察窗口。"""

    model_config = ConfigDict(extra="forbid")

    lookback: int = Field(
        default=20,
        ge=2,
        le=504,
        description="信号回看的交易日数量，使用截至当前决策时刻可见的历史数据。",
    )


def warmup(parameters: ParameterModel) -> int:
    """返回形成首个完整观察区间所需的日线数。"""
    return parameters.lookback + 1


def compute(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """在完整日线上标记收盘价首次突破此前窗口最高价的日期。"""
    parsed = ParameterModel.model_validate(parameters.model_dump())
    values: dict[str, pd.DataFrame] = {}
    for symbol, frame in frames.items():
        normalized = validate_input_frame(frame, symbol, ["date", "close"])
        close = pd.to_numeric(normalized["close"], errors="raise")
        if (close <= 0).any():
            raise ValueError(f"首次突破输入 {symbol} 含非正价格")
        prior_high = (
            close.shift(1).rolling(parsed.lookback, min_periods=parsed.lookback).max()
        )
        complete = (
            close.notna()
            & prior_high.notna()
            & close.shift(1).notna()
            & prior_high.shift(1).notna()
        )
        first = (close > prior_high) & (close.shift(1) <= prior_high.shift(1))
        value = first.astype(float).where(complete)
        values[instrument_id_for_frame(frame, symbol)] = pd.DataFrame(
            {"date": normalized["date"], "value": value}
        )
    result = build_factor_frame(FACTOR_ID, values, context)
    complete = result["value"].notna()
    no_event = complete & result["value"].eq(0)
    result.loc[no_event, "status"] = FactorStatus.CONFIRMED_NO_EVENT.value
    result["observation_complete"] = complete
    result["event_revision"] = (
        result["value"]
        .where(result["value"].eq(1))
        .map(lambda value: 1 if pd.notna(value) else pd.NA)
    )
    result["event_id"] = None
    result.loc[result["value"].eq(1), "event_id"] = (
        "first_breakout:"
        + result.loc[result["value"].eq(1), "instrument_id"].astype(str)
        + ":"
        + result.loc[result["value"].eq(1), "date"].astype(str)
    )
    validate_factor_frame(result)
    return result
