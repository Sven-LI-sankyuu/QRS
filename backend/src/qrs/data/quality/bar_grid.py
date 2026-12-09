"""从交易日历构造完整日内 bar 网格，保留午休、提前收盘和时区。"""

from __future__ import annotations

import pandas as pd


def intraday_bar_ends(calendar, sessions, minutes: int = 10) -> pd.DatetimeIndex:
    """只产生会话内完整 bar 的终点，休市不产生观测。"""
    if type(minutes) is not int or minutes < 1:
        raise ValueError("bar 分钟数必须为正整数")
    parts = []
    duration = pd.Timedelta(minutes=minutes)
    for session in sessions:
        opened, closed = calendar.session_open(session), calendar.session_close(session)
        break_start, break_end = (
            calendar.session_break_start(session),
            calendar.session_break_end(session),
        )
        intervals = (
            [(opened, break_start), (break_end, closed)]
            if pd.notna(break_start)
            else [(opened, closed)]
        )
        for begin, end in intervals:
            parts.extend(pd.date_range(begin + duration, end, freq=duration))
    return pd.DatetimeIndex(parts, tz="UTC")
