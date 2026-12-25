"""按标准源精确版本读取分区或历史基线，保留时间口径和原始资格边界。"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from qrs.io import read_json

from .access import check_feed_access
from .feed_batches import partition_bounds
from .feed_evidence import feed_manifest, read_operation
from .feed_index import feed_version
from .feed_merge import feed_root, read_partition


@read_operation
def read_feed_frame(
    registry,
    feed_id: str,
    revision: str,
    *,
    symbols: list[str],
    start: str,
    end_exclusive: str,
    fixed_membership: bool = True,
    require_research: bool = False,
    include_history: bool = False,
    allow_missing_symbols: bool = False,
    lineage_columns: bool = False,
    display_columns: tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """只读已冻结身份，所有请求标的和日期必须落在该版本的实际覆盖内。"""
    if display_columns is not None and (
        require_research or include_history or lineage_columns
    ):
        raise ValueError("展示列裁剪不能用于研究、历史或来源追踪")
    row = feed_version(registry, feed_id, revision)
    from qrs.data.research.input import frozen_feed_contract

    definition, _ = frozen_feed_contract(
        registry.settings, f"{feed_id}@{revision}", require_research=False
    )
    if not symbols or start >= end_exclusive:
        raise ValueError("标准源读取必须指定非空证券和有效半开日期区间")
    if row["audit_state"] != "passed":
        raise ValueError("标准源读取要求审计通过")
    manifest = feed_manifest(row)
    check_feed_access(
        registry.settings,
        feed_id,
        "derive" if require_research else "read",
        manifest=manifest,
        symbols=symbols,
        start=start,
        end_exclusive=end_exclusive,
        history=include_history,
    )
    if display_columns is not None and not manifest.get("fact_batches"):
        raise ValueError("展示列裁剪要求已发布的事实分块")
    if manifest.get("fact_batches") or include_history or require_research:
        from .feed_batches import legacy_batches, matching_entries

        first, last = partition_bounds(definition, start, end_exclusive)
        view = (
            manifest
            if manifest.get("fact_batches")
            else {
                "partitions": legacy_batches(
                    registry, manifest, symbols=symbols, start=first, end=last
                )
            }
        )
        requested = set(symbols)
        columns = (
            list(dict.fromkeys((*definition.key_columns, *display_columns)))
            if display_columns is not None
            else None
        )
        tables = [
            read_partition(
                feed_root(registry.settings, feed_id),
                entry,
                symbols=sorted(
                    requested.intersection(
                        entry.get("history_symbols", entry["symbols"])
                        if include_history
                        else entry["symbols"]
                    )
                ),
                start=first,
                end=last,
                history=include_history,
                lineage=True,
                columns=columns,
                cache_selection=display_columns is not None,
            )
            for entry in matching_entries(
                view,
                symbols=symbols,
                start=first,
                end=last,
                history=include_history,
            )
        ]
        selected = pd.concat(tables, ignore_index=True) if tables else pd.DataFrame()
        if definition.calendar == "per_record" and not selected.empty:
            selected = _local_interval(selected, start, end_exclusive)
    else:
        selected = _select_partitions(
            registry, manifest, definition, symbols, start, end_exclusive
        )
    if selected.empty:
        if allow_missing_symbols:
            return selected
        raise ValueError("指定标准源版本在请求区间没有数据")
    missing = sorted(set(symbols) - set(selected.symbol))
    if missing and not allow_missing_symbols:
        raise ValueError(f"标准源缺少指定标的或区间：{missing}")
    if (
        fixed_membership
        and definition.frequency == "1d"
        and definition.calendar != "per_record"
    ):
        from qrs.data.instruments.calendar import calendar_for_range

        end = pd.Timestamp(end_exclusive) - pd.Timedelta(days=1)
        calendar = calendar_for_range(definition.calendar, start, end)
        expected = set(calendar.sessions_in_range(start, end).strftime("%Y-%m-%d"))
        for symbol, group in selected.groupby("symbol"):
            observed = set(
                pd.to_datetime(group.timestamp, utc=True)
                .dt.tz_convert(definition.timezone)
                .dt.date.astype(str)
            )
            if observed != expected:
                raise ValueError(f"标准源 {symbol} 未完整覆盖实验交易日区间")
    keys = list(definition.key_columns)
    if require_research and not include_history:
        _validate_research_scope(registry, manifest, selected, keys)
    if lineage_columns:
        # 完整保留行级来源标记，避免大表投影时深拷贝全体业务键。
        return selected.sort_values(keys).reset_index(drop=True)
    if not include_history and "_qrs_eligibility" in selected:
        from .feed_batches import key_tokens

        selected.attrs["qrs_qualification"] = dict(
            zip(key_tokens(selected, keys), selected["_qrs_eligibility"], strict=True)
        )
        selected.attrs["qrs_publications"] = dict(
            zip(key_tokens(selected, keys), selected["_qrs_publication"], strict=True)
        )
    if not include_history:
        selected = selected.drop(
            columns=[name for name in selected if name.startswith("_qrs_")],
            errors="ignore",
        )
    return selected.sort_values(keys).reset_index(drop=True)


def _local_interval(frame, start, end_exclusive):
    """按原记录时区过滤本地交易日，不以世界时日期代替交易日。"""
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
    return frame.loc[
        local_days.ge(pd.Timestamp(start).date())
        & local_days.lt(pd.Timestamp(end_exclusive).date())
    ].copy()


def _select_partitions(registry, manifest, definition, symbols, start, end_exclusive):
    """按证券和日期筛选已核验分区，允许祖先在本范围没有记录。"""
    root = feed_root(registry.settings, manifest["feed_id"])
    first, last = partition_bounds(definition, start, end_exclusive)
    tables = [
        read_partition(root, entry)
        for entry in manifest["partitions"]
        if pd.Timestamp(entry["last"]) >= first
        and pd.Timestamp(entry["start"]) < last
        and set(symbols).intersection(entry["symbols"])
    ]
    frame = pd.concat(tables, ignore_index=True) if tables else pd.DataFrame()
    if frame.empty:
        return frame
    if definition.calendar == "per_record":
        return _local_interval(
            frame.loc[frame.symbol.isin(symbols)], start, end_exclusive
        )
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
    return selected


def _parent_manifest(registry, feed_id, revision):
    """沿标准版本复核历史；旧出处只验摘要，不启用旧格式读取。"""
    from qrs.io import sha256_file

    rows = registry._rows(
        "SELECT * FROM feed_revisions WHERE feed_id=? AND revision=?",
        (feed_id, revision),
    )
    if len(rows) != 1:
        raise ValueError("标准源父证据缺失或不唯一")
    path = Path(rows[0]["path"]) / "manifest.json"
    if sha256_file(path) != rows[0]["manifest_sha256"]:
        raise ValueError("标准源父证据摘要不一致")
    if rows[0]["storage_kind"] != "partitioned":
        return None
    row = feed_version(registry, feed_id, revision)
    return read_json(Path(row["path"]) / "manifest.json")


def validate_new_research_availability(settings, reference, symbols, start, end):
    """新冻结拒绝已被后续证据推翻的时间，已有冻结重放保持原输入。"""
    from .index import DataIndex

    registry = DataIndex(settings)
    feed_id, revision = reference.split("@")
    row = feed_version(registry, feed_id)
    manifest = read_json(Path(row["path"]) / "manifest.json")
    affected = []
    found = False
    for version in _ancestors(registry, manifest):
        if version["revision"] == revision:
            found = True
            break
        if version.get("availability_correction"):
            keys = version["contract"]["key_columns"]
            zone = version["contract"]["timezone"]
            for change in version["historical_changes"]:
                if "available_at" not in change["before"]:
                    continue
                key = dict(zip(keys, change["key"], strict=True))
                day = pd.Timestamp(key["timestamp"]).tz_convert(zone).date().isoformat()
                if key["symbol"] in symbols and start <= day < end:
                    affected.append(version["revision"])
    if found and affected:
        raise ValueError(
            "KNOWN_INVALID_AVAILABILITY：新研究不能沿用已被时间纠错推翻的引用："
            + reference
            + "；更正版本："
            + ",".join(sorted(set(affected)))
        )


def _ancestors(registry, manifest):
    """按冻结父链从新到旧读取，防止损坏的循环引用。"""
    seen = set()
    while True:
        if manifest["revision"] in seen:
            raise ValueError("标准源父版本链包含循环")
        seen.add(manifest["revision"])
        yield manifest
        if not manifest.get("parent_revision"):
            break
        manifest = _parent_manifest(
            registry, manifest["feed_id"], manifest["parent_revision"]
        )
        if manifest is None:
            break


def _validate_research_scope(registry, manifest, frame, keys):
    """资格归属于该次实际发布，同值重采不改变原资格。"""
    if not scope_qualification(registry, manifest, frame, keys).eq("research").all():
        raise ValueError("请求范围的 research 资格不足，包含未经研究核验的事实")


def scope_qualification(registry, manifest, frame, keys):
    """按实际事实批次返回资格，供研究和盘前范围比较共用。"""
    if "_qrs_eligibility" in frame:
        return pd.Series(
            frame["_qrs_eligibility"].to_numpy(),
            index=pd.MultiIndex.from_frame(frame[keys]),
        )
    if "qrs_qualification" in frame.attrs:
        from .feed_batches import key_tokens

        return pd.Series(
            key_tokens(frame, keys).map(frame.attrs["qrs_qualification"]).to_numpy(),
            index=pd.MultiIndex.from_frame(frame[keys]),
        )
    frame = frame.drop_duplicates(keys)
    index = pd.MultiIndex.from_frame(frame[keys])
    if not manifest.get("parent_revision"):
        return pd.Series(manifest["eligibility"], index=index)
    qualification = pd.Series("none", index=index)
    root = feed_root(registry.settings, manifest["feed_id"])
    for version in _ancestors(registry, manifest):
        for entry in version["partitions"]:
            if not set(frame.symbol).intersection(entry["symbols"]):
                continue
            prior = read_partition(root, entry)
            common = index.intersection(pd.MultiIndex.from_frame(prior[keys]))
            qualification.loc[common] = version.get(
                "batch_eligibility", version["eligibility"]
            )
    return qualification


def preview_feed(registry, row: dict, symbol: str | None = None) -> list[dict]:
    """预览最多十行；按分区筛选，绝不为抽屉加载全部分钟数据。"""
    from qrs.data.sources.us.massive.massive import json_records

    manifest = feed_manifest(row)
    check_feed_access(
        registry.settings,
        row["feed_id"],
        "read",
        manifest=manifest,
        symbols=[symbol] if symbol else manifest["symbols"],
    )
    if row["audit_state"] != "passed":
        raise ValueError("审计通过后才能预览样本")
    for entry in manifest["partitions"]:
        if symbol and symbol not in entry["symbols"]:
            continue
        frame = read_partition(
            feed_root(registry.settings, row["feed_id"]),
            entry,
            symbols=[symbol] if symbol else None,
        )
        selected = frame.loc[frame.symbol.eq(symbol)] if symbol else frame
        if not selected.empty:
            return json_records(selected.head(10))
    return []
