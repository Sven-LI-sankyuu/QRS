"""用标准交易日和实际可用时刻构造独立的合成日线发布样本。"""

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import get_feed

FEED = "demo.us_equity.1d.raw"


def settings_at(path):
    """隔离工作区和存储，不借用本机配置。"""
    result = Settings(path, path / "storage", path)
    result.ensure_directories()
    return result


def rows(symbol="A", *, day="2026-12-01", value=1.0, hour=22):
    """提供一个在纽约收盘后首次可知的独立事实。"""
    return pd.DataFrame(
        dict(
            symbol=[symbol],
            timestamp=[pd.Timestamp(day + "T21:00Z")],
            available_at=[pd.Timestamp(day + f"T{hour:02}:00Z")],
            open=[value],
            high=[value],
            low=[value],
            close=[value],
            volume=[100.0],
        )
    )


def publish(settings, frame, **kwargs):
    """通过正式合并保存受测源。"""
    kwargs.setdefault("eligibility", "research")
    return merge_feed(
        settings,
        FEED,
        frame,
        get_feed(FEED, settings).contract(),
        **kwargs,
    )
