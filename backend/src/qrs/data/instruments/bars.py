"""把来源行情转换为带完整血缘的标准美国股票日线。

研究与回测统一使用 Yahoo total-return 调整因子缩放 OHLC，避免拆股和现金分红在
价格序列中制造虚假跳变；原始行情、调整因子和公司行动仍完整保留用于审计。
"""

from __future__ import annotations

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from .instruments import InstrumentMapping

STANDARD_BAR_COLUMNS = [
    "instrument_id",
    "source_symbol",
    "vt_symbol",
    "exchange",
    "currency",
    "date",
    "datetime",
    "interval",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "turnover",
    "open_interest",
    "adjustment_factor",
    "raw_open",
    "raw_high",
    "raw_low",
    "raw_close",
    "raw_volume",
    "dividends",
    "split_numerator",
    "split_denominator",
    "source_id",
    "dataset_id",
    "revision",
]


def standardize_us_equity_daily(
    raw: pd.DataFrame,
    mapping: InstrumentMapping,
    dataset_id: str,
    revision: str,
) -> pd.DataFrame:
    """严格转换 Yahoo 原始日线，并输出唯一标准 Bar Schema。"""
    required = {
        "date",
        "open",
        "high",
        "low",
        "close",
        "adjclose",
        "volume",
        "dividends",
        "split_numerator",
        "split_denominator",
    }
    missing = sorted(required - set(raw.columns))
    if missing:
        raise ValueError(f"标准 Bar 输入缺少字段: {missing}")
    frame = raw.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    frame = frame.sort_values("date").reset_index(drop=True)
    numeric = sorted(required - {"date"})
    frame[numeric] = frame[numeric].apply(pd.to_numeric, errors="raise")
    if frame.empty or frame["date"].duplicated().any():
        raise ValueError("标准 Bar 输入为空或日期重复")
    if (frame[["open", "high", "low", "close", "adjclose"]] <= 0).any().any():
        raise ValueError("标准 Bar 输入含非正价格")
    factor = frame["adjclose"] / frame["close"]
    if not np.isfinite(factor).all() or (factor <= 0).any():
        raise ValueError("复权因子必须是有限正数")

    result = pd.DataFrame()
    result["instrument_id"] = [mapping.instrument_id] * len(frame)
    result["source_symbol"] = [mapping.source_symbol] * len(frame)
    result["vt_symbol"] = [mapping.vt_symbol] * len(frame)
    result["exchange"] = [mapping.exchange] * len(frame)
    result["currency"] = [mapping.currency] * len(frame)
    result["date"] = frame["date"].dt.date
    calendar = xcals.get_calendar(
        "XNYS",
        start=frame["date"].min() - pd.Timedelta(days=31),
        end=frame["date"].max() + pd.Timedelta(days=31),
    )
    result["datetime"] = [
        calendar.session_close(day).tz_convert("America/New_York")
        for day in frame["date"]
    ]
    result["interval"] = "1d"
    for column in ["open", "high", "low", "close"]:
        result[f"raw_{column}"] = frame[column]
        result[column] = frame[column] * factor
    result["volume"] = frame["volume"]
    result["turnover"] = np.nan
    result["open_interest"] = 0.0
    result["adjustment_factor"] = factor
    result["raw_volume"] = frame["volume"]
    result["dividends"] = frame["dividends"]
    result["split_numerator"] = frame["split_numerator"]
    result["split_denominator"] = frame["split_denominator"]
    result["source_id"] = mapping.source_id
    result["dataset_id"] = dataset_id
    result["revision"] = revision
    result = result[STANDARD_BAR_COLUMNS]
    if "available_at" in frame:
        result["available_at"] = pd.to_datetime(
            frame["available_at"], utc=True, errors="raise"
        )
        if (
            result["available_at"].isna().any()
            or (result["available_at"] < result["datetime"]).any()
        ):
            raise ValueError("标准 Bar 可用时间缺失或早于交易所收盘")
    invalid_ohlc = (result["high"] < result[["open", "close", "low"]].max(axis=1)) | (
        result["low"] > result[["open", "close", "high"]].min(axis=1)
    )
    if invalid_ohlc.any():
        raise ValueError("复权后的标准 Bar 含非法 OHLC")
    return result
