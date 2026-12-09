"""计算明确成交额来源的相对活动和 Amihud 非流动性。

收益使用复权收盘价；成交额使用声明的实际成交额或原始价格乘原始量代理。
完整窗口保留缺失，零分母标为无定义，不自动更换成交额来源。
"""

from __future__ import annotations

from typing import Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)


class TurnoverParameters(BaseModel):
    """冻结完整观察窗口与实际使用的成交额来源。"""

    model_config = ConfigDict(extra="forbid")
    window: int = Field(
        default=20, ge=2, le=252, description="完整交易日窗口，缺日保留缺失"
    )
    turnover_source: Literal["raw_price_times_raw_volume", "reported_turnover"] = Field(
        default="raw_price_times_raw_volume",
        description="原始价量代理或明确报告的实际成交额，禁止自动切换",
    )


def _turnover(frame: pd.DataFrame, symbol: str, source: str) -> pd.Series:
    """只读取声明来源，拒绝负值、无穷值和非法原始价格。"""
    import numpy as np

    if source == "reported_turnover":
        normalized = validate_input_frame(frame, symbol, ["date", "reported_turnover"])
        value = pd.to_numeric(normalized["reported_turnover"], errors="raise")
    elif source == "raw_price_times_raw_volume":
        normalized = validate_input_frame(
            frame, symbol, ["date", "raw_close", "raw_volume"]
        )
        price = pd.to_numeric(normalized["raw_close"], errors="raise")
        volume = pd.to_numeric(normalized["raw_volume"], errors="raise")
        if (price.dropna() <= 0).any() or (volume.dropna() < 0).any():
            raise ValueError(f"成交额输入 {symbol} 的原始价量非法")
        value = price * volume
    else:
        raise ValueError(f"未知成交额来源：{source}")
    if (value.dropna() < 0).any() or not np.isfinite(value.dropna()).all():
        raise ValueError(f"成交额输入 {symbol} 含负值或无穷值")
    return value


def _result(
    factor_id: str,
    values: dict[str, pd.DataFrame],
    undefined: dict[str, pd.Series],
    context: FactorContext,
) -> pd.DataFrame:
    """保存原始值，并把已观察的零分母与输入缺失分开。"""
    result = build_factor_frame(factor_id, values, context)
    for instrument, mask in undefined.items():
        dates = set(values[instrument].loc[mask, "date"])
        selected = result.instrument_id.eq(instrument) & pd.to_datetime(
            result.date
        ).isin(pd.to_datetime(list(dates)))
        result.loc[selected, "status"] = "not_applicable"
    return result


def compute_relative_turnover(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """比较当日成交额与不含当日的历史均值，零基线保持无定义。"""
    parsed = TurnoverParameters.model_validate(parameters.model_dump())
    values: dict[str, pd.DataFrame] = {}
    undefined: dict[str, pd.Series] = {}
    for symbol, frame in frames.items():
        normalized = validate_input_frame(frame, symbol, ["date"])
        turnover = _turnover(normalized, symbol, parsed.turnover_source)
        baseline = (
            turnover.shift(1).rolling(parsed.window, min_periods=parsed.window).mean()
        )
        key = instrument_id_for_frame(normalized, symbol)
        values[key] = pd.DataFrame(
            {
                "date": normalized.date,
                "value": turnover / baseline.where(baseline > 0) - 1,
            }
        )
        undefined[key] = baseline.eq(0) & turnover.notna()
    return _result("relative_turnover", values, undefined, context)


def compute_amihud_illiquidity(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """计算每百万成交额的绝对价格变动，完整窗口中的零成交额不填零。"""
    parsed = TurnoverParameters.model_validate(parameters.model_dump())
    values: dict[str, pd.DataFrame] = {}
    undefined: dict[str, pd.Series] = {}
    for symbol, frame in frames.items():
        normalized = validate_input_frame(frame, symbol, ["date", "close"])
        close = pd.to_numeric(normalized.close, errors="raise")
        if (close.dropna() <= 0).any():
            raise ValueError(f"非流动性输入 {symbol} 含非正复权价格")
        turnover = _turnover(normalized, symbol, parsed.turnover_source)
        returns = close.pct_change(fill_method=None).abs()
        daily = returns / turnover.where(turnover > 0)
        value = (
            daily.rolling(parsed.window, min_periods=parsed.window).mean() * 1_000_000
        )
        key = instrument_id_for_frame(normalized, symbol)
        values[key] = pd.DataFrame({"date": normalized.date, "value": value})
        full_inputs = (
            (returns.notna() & turnover.notna())
            .rolling(parsed.window, min_periods=parsed.window)
            .sum()
            .eq(parsed.window)
        )
        undefined[key] = full_inputs & turnover.eq(0).rolling(
            parsed.window, min_periods=parsed.window
        ).sum().gt(0)
    return _result("amihud_illiquidity", values, undefined, context)
