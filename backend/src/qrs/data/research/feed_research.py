"""将标准源日线按精确版本接入既有研究读取。

来源完整性与研究资格分别核对，未开放的行情类型或财务源不能借目录归类
进入日线回测。交易日收盘假设仅在实验显式冻结时采用并保留真实获取时刻。
"""

from __future__ import annotations

import pandas as pd

from qrs.data.assets.contracts import DatasetRef, DataSourceDefinition
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.data.instruments import standardize_us_equity_daily, us_equity_mapping


def feed_source_definition(settings, reference: DatasetRef):
    """按精确数据版本提供能力标签，交易适配器另行核对执行能力。"""
    from qrs.data.research.input import frozen_feed_contract

    identity = reference.feed_id or reference.dataset_id
    validate_feed_reference(settings, reference)
    feed, _ = frozen_feed_contract(
        settings,
        f"{identity}@{reference.revision}",
        symbols=reference.symbols,
        start=str(reference.start),
        end_exclusive=str(reference.end_exclusive),
    )
    return DataSourceDefinition(
        source_id="data_feed",
        name=feed.name,
        description="已发布并通过研究资格核验的冻结版本",
        markets=[feed.topic],
        frequencies=[feed.frequency],
        data_kinds=[feed.data_kind],
        supports_incremental_update=False,
        research_ready=True,
    )


def validate_feed_reference(settings, reference: DatasetRef) -> dict:
    """只核对数据声明与冻结事实，不根据交易品种映射推导市场规则。"""
    from qrs.data.research.input import frozen_feed_contract

    feed, manifest = frozen_feed_contract(
        settings,
        f"{reference.feed_id or reference.dataset_id}@{reference.revision}",
        symbols=reference.symbols,
        start=str(reference.start),
        end_exclusive=str(reference.end_exclusive),
    )
    if (
        feed.frequency != reference.frequency
        or feed.price_adjustment != reference.price_adjustment
    ):
        raise ValueError("标准源频率或价格口径与冻结声明冲突")
    if (
        str(reference.start) < manifest["start"]
        or str(reference.end_exclusive) > manifest["end_exclusive"]
    ):
        raise ValueError("实验区间超出标准源版本覆盖")
    return manifest


def validate_feed_execution(settings, reference: DatasetRef):
    """登记前核对现有交易适配范围；纯因子研究独立使用时点面板。"""
    from qrs.data.research.input import frozen_feed_contract

    contract, _ = frozen_feed_contract(
        settings,
        f"{reference.feed_id or reference.dataset_id}@{reference.revision}",
        symbols=reference.symbols,
        start=str(reference.start),
        end_exclusive=str(reference.end_exclusive),
    )
    if (
        contract.calendar,
        contract.timezone,
        contract.currency,
        contract.price_adjustment,
        reference.instrument_mapping_revision,
    ) != ("XNYS", "America/New_York", "USD", "total_return", "us-equity-smart-v1"):
        raise ValueError(
            "当前交易Bar适配器仅实现美股总回报日线；纯因子研究使用统一研究输入"
        )
    return contract


def load_feed_frames(settings, reference: DatasetRef) -> dict[str, pd.DataFrame]:
    """复用原读取资格或标准 Bar 转换，证券与日期子集不另行复制整库。"""
    validate_feed_reference(settings, reference)
    validate_feed_execution(settings, reference)
    registry = DataIndex(settings)
    identity = reference.feed_id or reference.dataset_id
    frame = read_feed_frame(
        registry,
        identity,
        reference.revision,
        symbols=reference.symbols,
        start=str(reference.start),
        end_exclusive=str(reference.end_exclusive),
        require_research=True,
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
