"""将标准源日线按精确版本接入既有研究读取。

来源完整性与研究资格分别核对，未开放的行情类型或财务源不能借目录归类
进入日线回测。交易日收盘假设仅在实验显式冻结时采用并保留真实获取时刻。
"""

from __future__ import annotations

import pandas as pd

from qrs.data.assets.contracts import DatasetRef, DataSourceDefinition
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.index import DataIndex
from qrs.data.instruments import standardize_us_equity_daily, us_equity_mapping


def feed_source_definition(settings, reference: DatasetRef):
    """按冻结版本提供研究兼容范围，保持供应商能力目录的既有身份。"""
    identity = reference.feed_id or reference.dataset_id
    validate_feed_reference(settings, reference)
    feed = get_feed(identity, settings)
    return DataSourceDefinition(
        source_id="data_feed",
        name=feed.name,
        description=f"{feed.provider} 已发布并通过研究资格核验的日线版本",
        markets=["us_equity"],
        frequencies=[feed.frequency],
        data_kinds=[feed.data_kind],
        supports_incremental_update=False,
        research_ready=True,
    )


def validate_feed_reference(settings, reference: DatasetRef) -> dict:
    """验证精确标准源身份、原来源资格及合同区间，禁止资格自动升级。"""
    registry = DataIndex(settings)
    identity = reference.feed_id or reference.dataset_id
    definition = get_feed(identity, settings)
    row = feed_version(registry, identity, reference.revision)
    if row["audit_state"] != "passed" or row["eligibility"] != "research":
        raise ValueError("标准源该版本尚未开放正式研究读取")
    if (
        definition.data_kind,
        definition.frequency,
        definition.calendar,
        definition.timezone,
        definition.currency,
        definition.price_adjustment,
    ) != (
        "equity_bars",
        "1d",
        "XNYS",
        "America/New_York",
        "USD",
        reference.price_adjustment,
    ):
        raise ValueError("该标准源的数据类型尚未接入美股日线研究合同")
    if (
        reference.start.isoformat() < row["start"]
        or reference.end_exclusive.isoformat() > row["end_exclusive"]
    ):
        raise ValueError("实验区间超出标准源版本覆盖")
    from pathlib import Path

    from qrs.io import read_json

    return read_json(Path(row["path"]) / "manifest.json")


def load_feed_frames(settings, reference: DatasetRef) -> dict[str, pd.DataFrame]:
    """复用原读取资格或标准 Bar 转换，证券与日期子集不另行复制整库。"""
    validate_feed_reference(settings, reference)
    registry = DataIndex(settings)
    identity = reference.feed_id or reference.dataset_id
    frame = read_feed_frame(
        registry,
        identity,
        reference.revision,
        symbols=reference.symbols,
        start=str(reference.start),
        end_exclusive=str(reference.end_exclusive),
    )
    result = {}
    for symbol in reference.symbols:
        selected = frame.loc[frame.symbol.eq(symbol)].copy()
        selected["date"] = selected.timestamp.dt.tz_convert("America/New_York").dt.date
        for field in ("open", "high", "low", "close"):
            selected[field] = selected["raw_" + field]
        retrieved = selected.available_at.copy()
        selected.drop(columns="available_at", inplace=True)
        bars = standardize_us_equity_daily(
            selected,
            us_equity_mapping("data_feed", symbol),
            identity,
            reference.revision,
        )
        bars["retrieved_at"] = retrieved.to_numpy()
        if reference.availability_policy == "session_close":
            bars["available_at"] = pd.to_datetime(bars.datetime, utc=True)
        else:
            bars["available_at"] = retrieved.to_numpy()
        result[symbol] = bars
    return result
