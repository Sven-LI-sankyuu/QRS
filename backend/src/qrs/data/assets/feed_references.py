"""为部署盘前输入提供不可变标准源引用，读取时核对清单与分区原件摘要。"""

from pathlib import Path
from typing import Any

import pandas as pd

from qrs.data.assets.index import DataIndex
from qrs.io import read_json, sha256_file

from .feed_merge import feed_root, read_partition
from .feeds import get_feed


def latest_feed(registry: DataIndex, feed_id: str) -> dict[str, Any]:
    """选择最新已审计版本，缺失或审计失败直接阻断新输入准备。"""
    from .feed_index import feed_version

    row = feed_version(registry, feed_id)
    if row["audit_state"] != "passed":
        raise ValueError(f"标准源缺少已审计版本：{feed_id}")
    manifest = Path(row["path"]) / "manifest.json"
    if sha256_file(manifest) != row["manifest_sha256"]:
        raise ValueError("标准源版本清单摘要不符")
    return dict(row)


def read_feed_reference(registry: DataIndex, reference: dict[str, Any]) -> pd.DataFrame:
    """按精确版本读取，不将原始数据复制到部署目录。"""
    from .feed_index import feed_version
    from .feed_read import read_feed_frame

    row = feed_version(registry, reference["feed_id"], reference["revision"])
    manifest = Path(row["path"]) / "manifest.json"
    if (
        str(manifest) != reference["path"]
        or sha256_file(manifest) != reference["sha256"]
    ):
        raise ValueError("部署引用的标准源清单身份或摘要不符")
    from .access import check_feed_access

    check_feed_access(
        registry.settings,
        reference["feed_id"],
        "derive",
        manifest=read_json(manifest),
        symbols=reference["symbols"],
    )
    return read_feed_frame(
        registry,
        reference["feed_id"],
        reference["revision"],
        symbols=reference["symbols"],
        start=reference["start"],
        end_exclusive=reference["end_exclusive"],
    )


def reference_frame(
    registry: DataIndex, feed_id: str, *, end_exclusive: str, start: str | None = None
) -> tuple[dict[str, Any], pd.DataFrame]:
    """选择明确日期范围内的实际主体，保存完整版本、范围与摘要。"""
    row = latest_feed(registry, feed_id)
    definition = get_feed(feed_id, registry.settings)
    path = Path(row["path"])
    manifest = read_json(path / "manifest.json")
    from .access import check_feed_access

    check_feed_access(
        registry.settings,
        feed_id,
        "derive",
        manifest=manifest,
        symbols=manifest["symbols"],
    )
    if row["end_exclusive"] < end_exclusive:
        raise ValueError(
            f"标准源尚未覆盖目标日期：{feed_id}，截止 {row['end_exclusive']}"
        )
    start = start or row["start"]
    first = pd.Timestamp(start, tz=definition.timezone).tz_convert("UTC")
    last = pd.Timestamp(end_exclusive, tz=definition.timezone).tz_convert("UTC")
    frame = pd.concat(
        [
            read_partition(feed_root(registry.settings, feed_id), entry)
            for entry in manifest["partitions"]
            if pd.Timestamp(entry["last"]) >= first
            and pd.Timestamp(entry["start"]) < last
        ],
        ignore_index=True,
    )
    days = (
        pd.to_datetime(frame.timestamp, utc=True)
        .dt.tz_convert(definition.timezone)
        .dt.date.astype(str)
    )
    frame = frame.loc[days.ge(start) & days.lt(end_exclusive)].copy()
    if frame.empty:
        raise ValueError("标准源在目标区间没有实际数据")
    reference = {
        "feed_id": feed_id,
        "revision": row["revision"],
        "symbols": sorted(frame.symbol.unique()),
        "start": start,
        "end_exclusive": end_exclusive,
        "path": str(path / "manifest.json"),
        "sha256": row["manifest_sha256"],
    }
    return reference, frame


def read_source_table(path: Path, symbols: list[str] | None = None) -> pd.DataFrame:
    """兼容历史单表证据；新证据按已审计分区清单读取且逐分区验摘要。"""
    if path.suffix != ".json":
        return pd.read_parquet(
            path, filters=[("source_symbol", "in", symbols)] if symbols else None
        )
    manifest = read_json(path)
    if (
        manifest.get("schema_version") != "data-feed-1.0"
        or manifest["audit_state"] != "passed"
    ):
        raise ValueError("来源证据必须是审计通过的标准源清单")
    root = path.parents[2]
    frames = [
        read_partition(root, entry)
        for entry in manifest["partitions"]
        if not symbols or set(symbols).intersection(entry["symbols"])
    ]
    frame = pd.concat(frames, ignore_index=True)
    return frame.loc[frame.source_symbol.isin(symbols)] if symbols else frame


def target_feed(registry: DataIndex, feed_id: str, target: str, *, symbols=()) -> dict:
    """选定最近一次发布，核对目标日真实分区和本次显式要求的证券。"""
    from datetime import date, timedelta

    day = date.fromisoformat(target)
    row = latest_feed(registry, feed_id)
    if not row["start"] <= target < row["end_exclusive"]:
        raise ValueError(f"标准源未覆盖目标日：{feed_id} {target}")
    reference, _ = reference_frame(
        registry, feed_id, start=target, end_exclusive=str(day + timedelta(days=1))
    )
    if reference["revision"] != row["revision"]:
        raise ValueError(f"核验期间标准源换版：{feed_id}")
    if missing := sorted(set(symbols) - set(reference["symbols"])):
        raise ValueError(f"标准源目标日缺少标的：{missing}")
    return row
