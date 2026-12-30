"""按实际发布批次保留事实、资格与前值位置，读取不回放无关版本。

批次文件只追加新事实或明确修订；旧文件通过键级排除和时间纠错引用保留。
日线按证券与时间分块，完整快照仍按批保存。原件证据独立内容寻址留存一次。
"""

import hashlib
import json
import os
import tempfile
from collections import OrderedDict
from copy import deepcopy
from threading import Lock
from uuid import uuid4

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from qrs.io import sha256_file, write_json

from .access import authorization_scope
from .feed_evidence import evidence_json
from .paths import dataset_file, open_verified_dataset_file

INTERNAL = ("_qrs_eligibility", "_qrs_publication")


_selections: OrderedDict[tuple, pa.Table] = OrderedDict()
_selection_lock = Lock()


def _display_frame(handle, digest, columns, filters, symbols, start, end):
    """只复用校验过的物理列切片。版本选键、修订、可知时间和授权仍逐次应用。"""
    key = (
        handle.name,
        digest,
        tuple(columns) if columns is not None else None,
        tuple(symbols) if symbols is not None else None,
        start,
        end,
    )
    with _selection_lock:
        table = _selections.get(key)
        if table is not None:
            _selections.move_to_end(key)
    if table is None:
        table = pq.read_table(handle, columns=columns, filters=filters or None)
        # 按底层缓冲区限量，避免小切片隐式保留整块行情。
        if table.get_total_buffer_size() <= 512 * 1024:
            with _selection_lock:
                _selections[key] = table
                if len(_selections) > 128:
                    _selections.popitem(last=False)
    return table.to_pandas()


def immutable_bytes(path, raw):
    """同步临时文件后原子发布内容对象，已有对象必须与原字节一致。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()
    if path.exists():
        if sha256_file(path) != digest:
            raise ValueError(f"内容对象 SHA-256 不匹配: {path}")
        return
    descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    temporary = path.parent / name
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if sha256_file(path) != digest:
                raise ValueError(f"内容对象 SHA-256 不匹配: {path}") from None
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def key_tokens(frame, keys):
    """把业务键规范为完整精度的稳定字符串，供排除与纠错定位。"""
    return pd.Series(
        [
            json.dumps(
                [
                    pd.Timestamp(value).isoformat() if key == "timestamp" else value
                    for key, value in zip(keys, record, strict=True)
                ],
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
            )
            for record in frame[keys].itertuples(index=False, name=None)
        ],
        index=frame.index,
        dtype=str,
    )


def partition_frame(
    root,
    entry,
    *,
    symbols=None,
    start=None,
    end=None,
    history=False,
    lineage=False,
    columns=None,
    cache_selection=False,
):
    """同句柄核验并按条件解码实际分块，逻辑排除不会删除历史原件。"""
    filters = []
    if symbols is not None:
        filters.append(("symbol", "in", list(symbols)))
    if start is not None:
        filters.append(
            (
                "timestamp",
                ">=",
                pa.scalar(pd.Timestamp(start).value, type=pa.timestamp("ns", tz="UTC")),
            )
        )
    if end is not None:
        filters.append(
            (
                "timestamp",
                "<",
                pa.scalar(pd.Timestamp(end).value, type=pa.timestamp("ns", tz="UTC")),
            )
        )
    with open_verified_dataset_file(
        root, entry["file"], entry["sha256"], reuse_digest=True
    ) as handle:
        frame = (
            _display_frame(
                handle, entry["sha256"], columns, filters, symbols, start, end
            )
            if cache_selection
            else pd.read_parquet(handle, filters=filters or None, columns=columns)
        )
    for name, value in entry.get("default_fields", {}).items():
        if name not in frame and (columns is None or name in columns):
            frame[name] = value
    if entry.get("canonical_ohlcv"):
        from .canonical_schema import coerce_ohlcv_frame

        frame = coerce_ohlcv_frame(frame)
    if frame.empty:
        return frame
    if (
        not any(
            entry.get(name)
            for name in (
                "excluded_keys",
                "availability_corrections",
                "revised_keys",
            )
        )
        and entry.get("selected_keys") is None
    ):
        if lineage:
            frame["_qrs_eligibility"] = entry.get("eligibility", "none")
            frame["_qrs_publication"] = entry.get("publication_id", "")
        return frame.reset_index(drop=True)
    keys = entry.get("key_columns", ["symbol", "timestamp"])
    encoded = key_tokens(frame, keys)
    selected = entry.get("selected_keys")
    if selected is not None:
        # 图表通常只取少数记录。用本页键求交集，避免为整份历史分配哈希表。
        if cache_selection and len(encoded) < len(selected):
            selected = set(encoded).intersection(selected)
        frame = frame.loc[encoded.isin(selected)].copy()
        encoded = encoded.loc[frame.index]
    if not history and entry.get("excluded_keys"):
        frame = frame.loc[~encoded.isin(entry["excluded_keys"])].copy()
        encoded = encoded.loc[frame.index]
    overrides = entry.get("availability_corrections", {})
    if overrides and "available_at" in frame:
        replacements = encoded.map(overrides)
        changed = replacements.notna()
        frame.loc[changed, "available_at"] = pd.to_datetime(
            replacements.loc[changed], utc=True
        )
    if lineage:
        frame["_qrs_eligibility"] = entry.get("eligibility", "none")
        frame["_qrs_publication"] = entry.get("publication_id", "")
        revised = encoded.isin(entry.get("revised_keys", [])) | encoded.isin(overrides)
        if revised.any():
            frame["revision_available_at"] = frame.available_at.where(revised)
    return frame.reset_index(drop=True)


def publication_evidence(root, metadata):
    """证据按内容保存一次，分块只记录位置和摘要。"""
    raw = json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2).encode()
    digest = hashlib.sha256(raw).hexdigest()
    relative = "publications/" + digest + ".json"
    path = root / relative
    immutable_bytes(path, raw)
    return dict(file=relative, sha256=digest)


def entry_evidence(root, entry):
    """只读取实际依赖批次的证据，索引不提供授权结论。"""
    if "publication" not in entry:
        return entry.get("publication_metadata", {})
    ref = entry["publication"]
    return evidence_json(dataset_file(root, ref["file"]), ref["sha256"])


def dependency_evidence(root, entry, *, symbols=None, start=None, end=None):
    """返回实际分块和相交纠时范围的证据，其他键的纠时不扩大本次依赖。"""
    reference = entry.get("publication", {})
    yield (
        (reference.get("file"), reference.get("sha256"), entry.get("publication_id")),
        entry_evidence(root, entry),
    )
    covered = set()
    for correction in matching_entries(
        {"partitions": list(reversed(entry.get("correction_evidence", [])))},
        symbols=symbols,
        start=start,
        end=end,
    ):
        affected = []
        for token in correction.get("affected_keys", []):
            key = dict(zip(entry["key_columns"], json.loads(token), strict=True))
            instant = pd.Timestamp(key["timestamp"])
            if (
                (symbols is None or key["symbol"] in symbols)
                and (start is None or instant >= pd.Timestamp(start))
                and (end is None or instant < pd.Timestamp(end))
            ):
                affected.append(token)
        affected = set(affected) - covered
        if not affected:
            continue
        covered.update(affected)
        reference = correction["publication"]
        yield (
            (reference["file"], reference["sha256"], None),
            entry_evidence(root, correction),
        )


def selection_revision(manifest, frame):
    """按实际消费行选择最后影响它们的发布，无关日期追加不改变观察身份。"""
    if not manifest.get("fact_batches"):
        return manifest["revision"]
    publications = set(frame["_qrs_publication"])
    tokens = set(key_tokens(frame, manifest["contract"]["key_columns"]))
    candidates = []
    for entry in manifest["partitions"]:
        if entry.get("publication_id") not in publications:
            continue
        candidates.append(
            (
                entry.get("publication_order", 0),
                entry.get("value_revision", entry.get("evidence_revision"))
                or manifest["revision"],
            )
        )
        for correction in entry.get("correction_evidence", []):
            if tokens.intersection(correction["affected_keys"]):
                candidates.append(
                    (
                        correction.get(
                            "evidence_order", entry.get("evidence_order", 0)
                        ),
                        correction.get("evidence_revision") or manifest["revision"],
                    )
                )
    if not candidates:
        raise ValueError("消费行缺少对应发布身份")
    return max(candidates)[1]


def partition_bounds(definition, start, end_exclusive):
    """分区筛选和来源核验共用 UTC 候选范围。逐行时区的日期在读取后精确裁剪。"""
    first = (
        pd.Timestamp(start, tz=definition.timezone).tz_convert("UTC") if start else None
    )
    last = (
        pd.Timestamp(end_exclusive, tz=definition.timezone).tz_convert("UTC")
        if end_exclusive
        else None
    )
    if definition.calendar == "per_record":
        if first is not None:
            first -= pd.Timedelta(days=1)
        if last is not None:
            last += pd.Timedelta(days=1)
    return first, last


def matching_entries(manifest, *, symbols=None, start=None, end=None, history=False):
    """在解码前按证券、UTC边界及有效记录数收窄分块。"""
    selected = set(symbols) if symbols is not None else None
    for entry in manifest["partitions"]:
        if not history and entry["rows"] == 0:
            continue
        subjects = (
            entry.get("history_symbols", entry["symbols"])
            if history
            else entry["symbols"]
        )
        first = (
            entry.get("history_start", entry["start"]) if history else entry["start"]
        )
        last = entry.get("history_last", entry["last"]) if history else entry["last"]
        if selected is not None and selected.isdisjoint(subjects):
            continue
        if start is not None and pd.Timestamp(last) < pd.Timestamp(start):
            continue
        if end is not None and pd.Timestamp(first) >= pd.Timestamp(end):
            continue
        yield entry


def source_references(
    settings, manifest, *, symbols=None, start=None, end=None, publication_ids=None
):
    """从所用分块收集精确原件，不把整条版本沿革作为本次依赖。"""
    if not manifest.get("fact_batches"):
        return manifest.get("source_refs", [])
    root = settings.storage_root / "data_feeds" / manifest["feed_id"]
    seen = set()
    refs = []
    for entry in matching_entries(manifest, symbols=symbols, start=start, end=end):
        if (
            publication_ids is not None
            and entry.get("publication_id") not in publication_ids
        ):
            continue
        for _, metadata in dependency_evidence(
            root, entry, symbols=symbols, start=start, end=end
        ):
            for ref in metadata.get("source_refs", []):
                key = json.dumps(ref, sort_keys=True, default=str)
                if key not in seen:
                    seen.add(key)
                    refs.append(ref)
    return refs


def legacy_batches(
    registry, manifest, *, symbols=None, start=None, end=None, persist=False
):
    """为既有冻结版本重建每次实际发布，写端可将证据固化而不改原清单。"""
    from .feed_read import _ancestors

    root = registry.settings.storage_root / "data_feeds" / manifest["feed_id"]
    keys = list(manifest["contract"]["key_columns"])
    entries = []
    current = {}
    prior_refs = set()
    for version in reversed(list(_ancestors(registry, manifest))):
        all_refs = version.get("source_refs", [])
        refs = [
            ref for ref in all_refs if json.dumps(ref, sort_keys=True) not in prior_refs
        ]
        prior_refs = {json.dumps(ref, sort_keys=True) for ref in all_refs}
        publication = version["revision"]
        meta = {
            key: version[key]
            for key in ("feed_id", "revision", "authorization_scope")
            if key in version
        }
        meta["source_refs"] = refs
        meta["eligibility"] = version.get("batch_eligibility", version["eligibility"])
        for source in matching_entries(version, symbols=symbols, start=start, end=end):
            frame = partition_frame(root, source, symbols=symbols, start=start, end=end)
            if frame.empty:
                continue
            tokens = key_tokens(frame, keys)
            introduced = []
            for _position, (token, row) in enumerate(
                zip(tokens, frame.to_dict("records"), strict=True)
            ):
                prior = current.get(token)
                comparison = {
                    key: value
                    for key, value in row.items()
                    if key not in {"retrieved_at", "available_at"}
                }
                if prior is not None:
                    previous, previous_entry = prior
                    equal = all(
                        (pd.isna(value) and pd.isna(previous.get(key)))
                        or value == previous.get(key)
                        for key, value in comparison.items()
                    )
                    if equal:
                        if version.get("availability_correction"):
                            previous_entry.setdefault("availability_corrections", {})[
                                token
                            ] = pd.Timestamp(row["available_at"]).isoformat()
                            previous["available_at"] = row["available_at"]
                        continue
                    previous_entry.setdefault("excluded_keys", []).append(token)
                    previous_entry["rows"] -= 1
                introduced.append(token)
                current[token] = (dict(row), None)
            if not introduced:
                continue
            entry = deepcopy(source)
            entry.update(
                partition=source["partition"] + "@" + publication,
                publication_id=publication,
                eligibility=meta["eligibility"],
                key_columns=keys,
                selected_keys=introduced,
                rows=len(introduced),
                publication_order=len(entries),
                evidence_revision=version["revision"],
            )
            introduced_frame = frame.loc[tokens.isin(introduced)]
            from qrs.data.quality.feed_validation import partition_ranges

            from .feeds import get_feed

            entry.update(
                symbols=sorted(introduced_frame.symbol.unique()),
                symbol_ranges=partition_ranges(
                    get_feed(manifest["feed_id"], registry.settings), introduced_frame
                ),
                start=introduced_frame.timestamp.min().isoformat(),
                last=introduced_frame.timestamp.max().isoformat(),
            )
            entry["publication"] = publication_evidence(root, meta) if persist else None
            if not persist:
                entry.pop("publication")
                entry["publication_metadata"] = meta
            entry["revised_keys"] = [
                token
                for token in introduced
                if token
                in {key for item in entries for key in item.get("excluded_keys", [])}
            ]
            entries.append(entry)
            for token in introduced:
                current[token] = (current[token][0], entry)
    return entries


def merge_batches(
    registry,
    definition,
    parent,
    frame,
    evidence,
    source_refs,
    eligibility,
    accept_revision,
    *,
    correction=None,
    correction_revision=None,
    display=False,
    missing_only=False,
):
    """只追加实际新值，前值保留位置；时间纠错只覆盖明确指定的那次发布。"""
    from qrs.data.quality.feed_validation import partition_ranges

    from .feed_merge import HistoricalRevisionConflict, _merge_rows

    root = registry.settings.storage_root / "data_feeds" / definition.feed_id
    keys = list(definition.key_columns)
    entries = (
        deepcopy(parent["partitions"])
        if parent and parent.get("fact_batches")
        else legacy_batches(registry, parent, persist=True)
        if parent
        else []
    )
    for entry in entries:
        if entry.get("evidence_revision") is None:
            entry["evidence_revision"] = parent["revision"]
        for correction_evidence in entry.get("correction_evidence", []):
            if correction_evidence.get("evidence_revision") is None:
                correction_evidence["evidence_revision"] = parent["revision"]
    order = (
        max(
            (
                entry.get("evidence_order", entry.get("publication_order", 0))
                for entry in entries
            ),
            default=0,
        )
        + 1
    )
    if display:
        for entry in entries:
            entry["canonical_ohlcv"] = True
            if "provider_used" in frame:
                entry.setdefault("default_fields", {}).setdefault(
                    "provider_used", definition.provider
                )
    if parent and parent.get("fact_batches"):
        from .access import check_feed_access

        check_feed_access(
            registry.settings,
            definition.feed_id,
            "derive",
            manifest=parent,
            symbols=sorted(set(frame.symbol)),
            start=frame.timestamp.min()
            .tz_convert(definition.timezone)
            .date()
            .isoformat(),
            end_exclusive=(
                frame.timestamp.max().tz_convert(definition.timezone).date()
                + pd.Timedelta(days=1)
            ).isoformat(),
        )
    incoming = key_tokens(frame, keys)
    needed = set(incoming)
    old_tables = []
    subjects = set(frame.symbol.unique())
    lower = frame.timestamp.min()
    upper = frame.timestamp.max() + pd.Timedelta(nanoseconds=1)
    for entry in matching_entries(
        {"partitions": entries},
        symbols=subjects,
        start=lower,
        end=upper,
    ):
        old = partition_frame(
            root,
            entry,
            symbols=sorted(subjects.intersection(entry["symbols"])),
            start=lower,
            end=upper,
        )
        if not old.empty:
            # 单证券分块很小，逐块重建整批业务键的查找表会拖慢盘前发布。
            mask = key_tokens(old, keys).map(needed.__contains__)
            if mask.any():
                old_tables.append(old.loc[mask])
    old = (
        pd.concat(old_tables, ignore_index=True)
        if old_tables
        else pd.DataFrame(columns=frame.columns)
    )
    if not old.empty and old.duplicated(keys).any():
        raise ValueError("发布批次包含重复有效业务键")
    if missing_only:
        frame = frame.loc[~incoming.isin(set(key_tokens(old, keys)))].copy()
        incoming = key_tokens(frame, keys)
        if frame.empty:
            return (
                entries,
                dict(added_rows=0, overlap_rows=len(old), changed_rows=0),
                [],
                None,
            )
        old = old.iloc[:0]
    if correction is not None:
        if not correction_revision:
            raise ValueError("时间纠错必须指定被纠正的发布版本")
        from .feed_evidence import feed_manifest
        from .feed_index import feed_version

        target = feed_manifest(
            feed_version(registry, definition.feed_id, correction_revision)
        )
        target_id = target.get("publication_id", correction_revision)
        if target_id is None:
            raise ValueError("时间纠错目标须是引入实际事实的发布版本")
        changes = []
        matched = set()
        for entry in entries:
            if entry.get("publication_id") != target_id:
                continue
            prior = partition_frame(root, entry, history=True)
            prior_tokens = key_tokens(prior, keys)
            selected = prior.loc[prior_tokens.isin(needed)]
            if selected.empty:
                continue
            before = selected.set_index(keys)
            after = frame.set_index(keys).loc[before.index]
            columns = [
                key
                for key in frame.columns
                if key not in {*keys, "available_at", "retrieved_at"}
            ]
            if (
                not (
                    before[columns].eq(after[columns])
                    | (before[columns].isna() & after[columns].isna())
                )
                .all()
                .all()
            ):
                raise ValueError("时间纠错不能改变该次发布的业务值")
            modified = []
            for token, row in zip(
                key_tokens(selected, keys), selected.to_dict("records"), strict=True
            ):
                now = after.loc[tuple(row[key] for key in keys), "available_at"]
                matched.add(token)
                if pd.Timestamp(now) == pd.Timestamp(row["available_at"]):
                    continue
                entry.setdefault("availability_corrections", {})[token] = pd.Timestamp(
                    now
                ).isoformat()
                changes.append(
                    dict(
                        key=[row[key] for key in keys],
                        before={"available_at": row["available_at"]},
                        after={"available_at": now},
                        target_revision=correction_revision,
                    )
                )
                entry.setdefault("value_revision", entry.get("evidence_revision"))
                entry["evidence_revision"] = None
                entry["evidence_order"] = order
                modified.append(token)
            if modified:
                changed_frame = selected.loc[key_tokens(selected, keys).isin(modified)]
                entry.setdefault("correction_evidence", []).append(
                    dict(
                        publication=publication_evidence(
                            root,
                            dict(
                                authorization_scope=authorization_scope(
                                    registry.settings, definition.feed_id
                                ),
                                source_refs=source_refs,
                            ),
                        ),
                        rows=len(changed_frame),
                        symbols=sorted(changed_frame.symbol.unique()),
                        start=changed_frame.timestamp.min().isoformat(),
                        last=changed_frame.timestamp.max().isoformat(),
                        affected_keys=modified,
                        evidence_order=order,
                        evidence_revision=None,
                    )
                )
        if matched != needed:
            raise ValueError("时间纠错目标未包含全部指定业务键")
        clocks = {}
        for entry in matching_entries(
            {"partitions": entries},
            symbols=list(frame.symbol.unique()),
            start=frame.timestamp.min(),
            end=frame.timestamp.max() + pd.Timedelta(nanoseconds=1),
            history=True,
        ):
            prior = partition_frame(root, entry, history=True)
            for token, instant in zip(
                key_tokens(prior, keys), prior.available_at, strict=True
            ):
                if token in needed:
                    clocks.setdefault(token, []).append(
                        (entry.get("publication_order", 0), pd.Timestamp(instant))
                    )
        for releases in clocks.values():
            moments = [instant for _, instant in sorted(releases)]
            if any(
                later <= earlier
                for earlier, later in zip(moments, moments[1:], strict=False)
            ):
                raise ValueError(
                    "NON_MONOTONIC_AVAILABILITY：时间纠错颠倒了实际发布顺序"
                )
        return (
            entries,
            dict(added_rows=0, overlap_rows=len(frame), changed_rows=len(changes)),
            changes,
            None,
        )
    _, common, changes = _merge_rows(old, frame, keys)
    if changes:
        conflict = evidence / "historical-conflicts.json"
        write_json(
            conflict,
            dict(
                code=HistoricalRevisionConflict.code,
                changes=json.loads(
                    pd.Series(changes).to_json(orient="values", date_format="iso")
                ),
            ),
        )
        if not accept_revision:
            raise HistoricalRevisionConflict(conflict, len(changes))
    changed = {
        json.dumps(
            [
                pd.Timestamp(value).isoformat() if key == "timestamp" else value
                for key, value in zip(keys, item["key"], strict=True)
            ],
            ensure_ascii=False,
            default=str,
            separators=(",", ":"),
        )
        for item in changes
    }
    old_tokens = key_tokens(old, keys) if not old.empty else pd.Series(dtype=str)
    changed_mask = incoming.isin(changed)
    changed_symbols = set(frame.loc[changed_mask, "symbol"])
    actual = frame.loc[~incoming.isin(old_tokens) | changed_mask].copy()
    if changes:
        old_times = dict(
            zip(
                old_tokens,
                pd.to_datetime(old.available_at, utc=True),
                strict=True,
            )
        )
        for token, instant in zip(
            key_tokens(actual, keys),
            pd.to_datetime(actual.available_at, utc=True),
            strict=True,
        ):
            if token in changed and instant <= old_times[token]:
                raise ValueError(
                    "NON_MONOTONIC_AVAILABILITY：普通更正须晚于前次发布，同刻异值须先核对证据"
                )
    if actual.empty:
        return (
            entries,
            dict(added_rows=0, overlap_rows=common, changed_rows=0),
            [],
            None,
        )
    for entry in entries:
        affected = changed_symbols.intersection(entry["symbols"])
        if not affected or (
            "selected_keys" in entry and changed.isdisjoint(entry["selected_keys"])
        ):
            continue
        current = partition_frame(root, entry, symbols=sorted(affected))
        tokens = key_tokens(current, keys)
        removed = changed.intersection(tokens)
        if removed:
            for name in ("symbols", "start", "last"):
                entry.setdefault("history_" + name, deepcopy(entry[name]))
            entry["excluded_keys"] = sorted(
                set(entry.get("excluded_keys", [])) | removed
            )
            entry["rows"] -= len(removed)
            remaining = current.loc[~tokens.isin(removed)]
            bounds = entry["symbol_ranges"]
            for symbol in affected:
                bounds.pop(symbol, None)
            bounds.update(partition_ranges(definition, remaining))
            entry["symbols"] = sorted(bounds)
            if bounds:
                entry["start"] = min(
                    pd.Timestamp(item["first"], tz=item["timezone"]).tz_convert("UTC")
                    for item in bounds.values()
                ).isoformat()
                entry["last"] = max(
                    pd.Timestamp(item["last"], tz=item["timezone"]).tz_convert("UTC")
                    + pd.Timedelta(days=1)
                    - pd.Timedelta(nanoseconds=1)
                    for item in bounds.values()
                ).isoformat()
    publication = uuid4().hex
    meta = dict(
        feed_id=definition.feed_id,
        authorization_scope=authorization_scope(registry.settings, definition.feed_id),
        eligibility=eligibility,
        source_refs=source_refs,
    )
    witness = publication_evidence(root, meta)
    pattern = "%Y-%m" if definition.partition_granularity == "month" else "%Y"
    calendar_group = actual.timestamp.dt.tz_convert(definition.timezone).dt.strftime(
        pattern
    )
    split_symbols = definition.data_kind in {
        "equity_bars",
        "index_bars",
        "crypto_bars",
        "benchmark_series",
        "commodity_bars",
        "mark_price_bars",
        "funding_rate",
    }
    grouping = [actual.symbol, calendar_group] if split_symbols else [calendar_group]
    for number, (_, batch) in enumerate(actual.groupby(grouping, sort=True)):
        objects = root / "objects"
        objects.mkdir(exist_ok=True, parents=True)
        raw = batch.to_parquet(
            index=False,
            compression="zstd",
            row_group_size=1 if len(batch) <= 4096 else 512,
        )
        digest = hashlib.sha256(raw).hexdigest()
        path = objects / (digest + ".parquet")
        immutable_bytes(path, raw)
        entry = dict(
            partition=f"{publication}.{number}",
            file=str(path.relative_to(root)),
            sha256=digest,
            rows=len(batch),
            start=batch.timestamp.min().isoformat(),
            last=batch.timestamp.max().isoformat(),
            symbols=sorted(batch.symbol.unique()),
            symbol_ranges=partition_ranges(definition, batch),
            eligibility=eligibility,
            publication_id=publication,
            publication=witness,
            key_columns=keys,
            publication_order=order,
            evidence_revision=None,
        )
        revised = [key for key in key_tokens(batch, keys) if key in changed]
        if revised:
            entry["revised_keys"] = revised
        entries.append(entry)
    return (
        entries,
        dict(
            added_rows=len(frame) - common,
            overlap_rows=common,
            changed_rows=len(changes),
        ),
        changes,
        publication,
    )
