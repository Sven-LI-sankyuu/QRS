"""读取部署当前时刻已知的日线预热历史，逐证券核对真实交易日覆盖。

使用标准源分区及摘要读取，保留原 available_at，不生成研究资格或历史成分假设。
探索源只有显式记录的日历缺口可以按实际使用范围重新核验，其他质量缺陷仍拒绝。
"""

from datetime import datetime
from pathlib import Path

import exchange_calendars as xcals
import pandas as pd

from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.index import DataIndex
from qrs.io import read_json


def daily_warmup(settings, reference: str, symbols: list[str], *, as_of: datetime):
    """按精确版本返回已结束日线和覆盖证据，任何内部缺日均明确失败。"""
    if (
        reference.count("@") != 1
        or reference.endswith("@latest")
        or as_of.tzinfo is None
    ):
        raise ValueError("预热需要精确版本和带时区的当前时刻")
    if len(set(symbols)) != len(symbols):
        raise ValueError("预热证券重复")
    feed_id, revision = reference.split("@")
    index = DataIndex(settings)
    row = feed_version(index, feed_id, revision)
    definition = get_feed(feed_id, settings)
    manifest = read_json(Path(row["path"]) / "manifest.json")
    from qrs.data.assets.access import check_feed_access

    check_feed_access(settings, feed_id, "derive", manifest=manifest, symbols=symbols)
    if (
        definition.data_kind,
        definition.frequency,
        definition.calendar,
        definition.price_adjustment,
    ) != ("equity_bars", "1d", "XNYS", "raw"):
        raise ValueError("当前预热要求 XNYS 原始股票日线")
    if row["eligibility"] != "research" and not (
        row["eligibility"] == "none"
        and manifest.get("preserve_daily_gaps") is True
        and manifest.get("calendar_gaps")
    ):
        raise ValueError("预热源存在无法按证券覆盖重新核验的质量问题")
    calendar = xcals.get_calendar(
        definition.calendar,
        start=row["start"],
        end=pd.Timestamp(as_of).date() + pd.Timedelta(days=7),
    )
    closed = [
        d
        for d in calendar.sessions_in_range(row["start"], pd.Timestamp(as_of).date())
        if calendar.session_close(d).to_pydatetime() <= as_of
    ]
    if not closed:
        raise ValueError("预热时刻之前没有已结束交易日")
    required_end = closed[-1].date().isoformat()
    frame = read_feed_frame(
        index,
        feed_id,
        revision,
        symbols=symbols,
        start=row["start"],
        end_exclusive=row["end_exclusive"],
        fixed_membership=False,
    )
    if "available_at" not in frame:
        raise ValueError("预热源缺少可核验的 available_at")
    frame["available_at"] = pd.to_datetime(frame.available_at, utc=True)
    if frame.available_at.isna().any():
        raise ValueError("预热源存在未知可用时刻")
    days = (
        pd.to_datetime(frame.timestamp, utc=True)
        .dt.tz_convert(definition.timezone)
        .dt.date.astype(str)
    )
    frame = frame.loc[frame.available_at.le(as_of) & days.le(required_end)].copy()
    frame["session_date"] = days.loc[frame.index]
    coverage = {}
    for symbol in symbols:
        group = frame.loc[frame.symbol.eq(symbol)]
        if group.empty or group.session_date.max() != required_end:
            raise ValueError(f"预热缺少 {symbol} 目标收盘日 {required_end}")
        if group.session_date.duplicated().any():
            raise ValueError(f"预热 {symbol} 交易日重复")
        expected = {
            d.date().isoformat()
            for d in calendar.sessions_in_range(group.session_date.min(), required_end)
        }
        actual = set(group.session_date)
        if expected != actual:
            raise ValueError(
                f"预热 {symbol} 内部交易日缺口：{sorted(expected - actual)}"
            )
        coverage[symbol] = {
            "start": group.session_date.min(),
            "end": required_end,
            "sessions": len(group),
        }
    lineage = {
        "feed": reference,
        "manifest_sha256": row["manifest_sha256"],
        "source_eligibility": row["eligibility"],
        "scope": "deployment_current_asof_warmup",
        "as_of": as_of.isoformat(),
        "last_closed_session": required_end,
        "coverage": coverage,
    }
    return frame.reset_index(drop=True), lineage
