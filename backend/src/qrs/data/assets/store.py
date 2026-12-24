"""定位经过审计的 Dataset revision，并读取实验所需的日线表。"""

from __future__ import annotations

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.contracts import DatasetRef
from qrs.data.sources.registry import get_data_source
from qrs.data.universe.service import verify_universe_revision


def validate_dataset_ref(
    settings: Settings, reference: DatasetRef
) -> dict[str, object]:
    """验证合同引用与 manifest、质量报告和数据覆盖一致。"""
    if reference.universe_revision is not None:
        verify_universe_revision(
            settings, reference.universe_revision, reference.symbols
        )
    if reference.source_id == "data_feed":
        from qrs.data.research.feed_research import validate_feed_reference

        return validate_feed_reference(settings, reference)
    from .reference_access import check_dataset_access

    check_dataset_access(
        settings,
        reference.source_id,
        reference.dataset_id,
        reference.revision,
        "derive",
        symbols=reference.symbols,
    )
    return get_data_source(reference.source_id).validate_reference(settings, reference)


def benchmark_reference(data: DatasetRef) -> DatasetRef | None:
    """把实验基准和冻结回测区间展开成同一行情读取合同。"""
    reference = data.benchmark
    if reference is None:
        return None
    return DatasetRef(
        source_id=reference.source_id,
        dataset_id=reference.dataset_id,
        revision=reference.revision,
        symbols=[reference.symbol],
        start=data.start,
        end_exclusive=data.end_exclusive,
        frequency=data.frequency,
        instrument_mapping_revision=reference.instrument_mapping_revision,
        price_adjustment=data.price_adjustment,
        survivorship_bias="point_in_time",
    )


def load_dataset_frames(
    settings: Settings, reference: DatasetRef
) -> dict[str, pd.DataFrame]:
    """读取合同指定股票和日期范围，并再次执行质量审计。"""
    if reference.universe_revision is not None:
        verify_universe_revision(
            settings, reference.universe_revision, reference.symbols
        )
    if reference.source_id == "data_feed":
        from qrs.data.research.feed_research import load_feed_frames

        frames = load_feed_frames(settings, reference)
    else:
        from .reference_access import check_dataset_access

        check_dataset_access(
            settings,
            reference.source_id,
            reference.dataset_id,
            reference.revision,
            "derive",
            symbols=reference.symbols,
        )
        frames = get_data_source(reference.source_id).load_frames(settings, reference)
    if reference.availability_policy == "session_close":
        for frame in frames.values():
            if "datetime" not in frame:
                raise ValueError("日频收盘假设需要交易日历确定的标准 Bar 时刻")
            close = pd.to_datetime(frame["datetime"], utc=True, errors="raise")
            if close.isna().any():
                raise ValueError("日频收盘时刻不能为空")
            if "available_at" in frame:
                reported = pd.to_datetime(
                    frame["available_at"], utc=True, errors="raise"
                )
                if reported.isna().any():
                    raise ValueError("已记录的实际 available_at 不能为空")
                frame["available_at"] = pd.concat([close, reported], axis=1).max(axis=1)
            else:
                frame["available_at"] = close
    return frames
