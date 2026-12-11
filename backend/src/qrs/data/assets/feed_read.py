"""按标准源精确版本读取分区或历史基线，保留时间口径和原始资格边界。"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from qrs.io import read_json

from .feed_index import feed_version
from .feed_merge import feed_root, read_partition


def read_feed_frame(
    registry,
    feed_id: str,
    revision: str,
    *,
    symbols: list[str],
    start: str,
    end_exclusive: str,
    fixed_membership: bool = True,
) -> pd.DataFrame:
    """只读已冻结身份，所有请求标的和日期必须落在该版本的实际覆盖内。"""
    row = feed_version(registry, feed_id, revision)
    from qrs.data.research.input import frozen_feed_contract

    definition, _ = frozen_feed_contract(
        registry.settings, f"{feed_id}@{revision}", require_research=False
    )
    if not symbols or start >= end_exclusive:
        raise ValueError("标准源读取必须指定非空证券和有效半开日期区间")
    if row["audit_state"] != "passed":
        raise ValueError("标准源读取要求审计通过")
    root = feed_root(registry.settings, feed_id)
    manifest = read_json(Path(row["path"]) / "manifest.json")
    first = pd.Timestamp(start, tz=definition.timezone).tz_convert("UTC")
    last = pd.Timestamp(end_exclusive, tz=definition.timezone).tz_convert("UTC")
    tables = [
        read_partition(root, entry)
        for entry in manifest["partitions"]
        if pd.Timestamp(entry["last"]) >= first
        and pd.Timestamp(entry["start"]) < last
        and set(symbols).intersection(entry["symbols"])
    ]
    frame = pd.concat(tables, ignore_index=True) if tables else pd.DataFrame()
    if frame.empty:
        raise ValueError("指定标准源版本在请求区间没有数据")
    if definition.calendar == "per_record":
        local_days = pd.Series(
            [
                stamp.tz_convert(zone).date()
                for stamp, zone in zip(
                    pd.to_datetime(frame.timestamp, utc=True),
                    frame.timezone,
                    strict=True,
                )
            ],
            index=frame.index,
        )
    else:
        local_days = (
            pd.to_datetime(frame.timestamp, utc=True)
            .dt.tz_convert(definition.timezone)
            .dt.date
        )
    selected = frame.loc[
        frame.symbol.isin(symbols)
        & local_days.ge(pd.Timestamp(start).date())
        & local_days.lt(pd.Timestamp(end_exclusive).date())
    ].copy()
    missing = sorted(set(symbols) - set(selected.symbol))
    if missing:
        raise ValueError(f"标准源缺少指定标的或区间：{missing}")
    if fixed_membership and (
        definition.data_kind,
        definition.frequency,
        definition.calendar,
    ) == (
        "equity_bars",
        "1d",
        "XNYS",
    ):
        from qrs.data.quality.audit import expected_sessions

        expected = expected_sessions(start, end_exclusive)
        for symbol, group in selected.groupby("symbol"):
            observed = set(
                pd.to_datetime(group.timestamp, utc=True)
                .dt.tz_convert(definition.timezone)
                .dt.date.astype(str)
            )
            if observed != expected:
                raise ValueError(f"标准源 {symbol} 未完整覆盖实验交易日区间")
    return selected.sort_values(list(definition.key_columns)).reset_index(drop=True)


def preview_feed(registry, row: dict, symbol: str | None = None) -> list[dict]:
    """预览最多十行；按分区筛选，绝不为抽屉加载全部分钟数据。"""
    from qrs.data.sources.massive.massive import json_records

    path = Path(row["path"])
    manifest = read_json(path / "manifest.json")
    if row["audit_state"] != "passed":
        raise ValueError("审计通过后才能预览样本")
    for entry in manifest["partitions"]:
        if symbol and symbol not in entry["symbols"]:
            continue
        frame = read_partition(feed_root(registry.settings, row["feed_id"]), entry)
        selected = frame.loc[frame.symbol.eq(symbol)] if symbol else frame
        if not selected.empty:
            return json_records(selected.head(10))
    return []
