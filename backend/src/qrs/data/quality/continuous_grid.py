"""生成全天 UTC 收盘网格并严格检查连续行情；零成交和缺行情保持各自含义。"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd

from qrs.data.assets.feeds import DataFeedDefinition

STEPS = {
    "1d": pd.Timedelta(days=1),
    "4h": pd.Timedelta(hours=4),
    "1h": pd.Timedelta(hours=1),
}


def continuous_starts(
    start: str | date | datetime | pd.Timestamp,
    end: str | date | datetime | pd.Timestamp,
    frequency: str,
) -> pd.DatetimeIndex:
    """返回左闭右开的完整开盘网格，日期归属使用 UTC 开盘日。"""
    step = STEPS[frequency]
    left, right = pd.Timestamp(start), pd.Timestamp(end)
    left = left.tz_localize("UTC") if left.tzinfo is None else left.tz_convert("UTC")
    right = (
        right.tz_localize("UTC") if right.tzinfo is None else right.tz_convert("UTC")
    )
    if left >= right or left.value % step.value or right.value % step.value:
        raise ValueError("全天行情范围须按 UTC 完整周期对齐")
    return pd.date_range(left, right, freq=step, inclusive="left")


def validate_continuous_bars(
    definition: DataFeedDefinition, frame: pd.DataFrame
) -> None:
    """验证跨度、收盘可用时间与首末记录间的每根行情，禁止填补停机。"""
    if definition.timezone != "UTC" or definition.time_basis != "bar_start":
        raise ValueError("全天研究行情要求 UTC bar_start 合同")
    step = STEPS[definition.frequency]
    for symbol, group in frame.groupby("symbol"):
        actual = pd.DatetimeIndex(group.timestamp).sort_values()
        expected = continuous_starts(
            actual.min(), actual.max() + step, definition.frequency
        )
        if not actual.equals(expected):
            raise ValueError(f"FEED_MISSING_BARS：{symbol} 全天网格缺失或未对齐")
        if (
            "bar_end" not in group
            or not (pd.to_datetime(group.bar_end, utc=True) - group.timestamp)
            .eq(step)
            .all()
        ):
            raise ValueError("FEED_INVALID_TIME：全天行情跨度与合同不一致")
