"""在发布边界统一日期、UTC 时刻与价格类型，保留原字段和缺失值的审计语义。"""

from __future__ import annotations

import pandas as pd


def coerce_date_column(series: pd.Series) -> pd.Series:
    """日期统一为 ISO 字符串，拒绝缺失与隐式截断的非零时分秒。"""
    result = []
    for value in series:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp) or stamp != stamp.normalize():
            raise ValueError("date 必须是完整日期，不能包含时分秒或空值")
        result.append(stamp.date().isoformat())
    return pd.Series(result, index=series.index, dtype="object", name=series.name)


def coerce_utc_timestamp(series: pd.Series) -> pd.Series:
    """时间戳必须自带时区，转换为 UTC 纳秒而不猜测本地时区。"""
    if any(pd.isna(value) or pd.Timestamp(value).tzinfo is None for value in series):
        raise ValueError("时间戳必须包含时区且不能为空")
    return pd.to_datetime(series, utc=True, errors="raise").astype(
        "datetime64[ns, UTC]"
    )


def coerce_ohlcv_frame(frame: pd.DataFrame, definition=None) -> pd.DataFrame:
    """所有供应商共用一个类型边界，非法数值由合同校验继续明确拒绝。"""
    result = frame.copy()
    for name in ("date", "reference_date"):
        if name in result:
            result[name] = coerce_date_column(result[name])
    for name in ("timestamp", "available_at", "bar_start", "bar_end", "reported_at"):
        if name in result:
            result[name] = coerce_utc_timestamp(result[name])
    for name in (
        "open",
        "high",
        "low",
        "close",
        "adjclose",
        "volume",
        "vwap",
        "amt",
        "raw_open",
        "raw_high",
        "raw_low",
        "raw_close",
        "dividends",
        "split_numerator",
        "split_denominator",
    ):
        if name in result:
            result[name] = pd.to_numeric(result[name], errors="raise").astype("float64")
    return result
