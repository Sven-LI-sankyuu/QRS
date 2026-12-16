"""在四道门禁通过后合并标准源，复用未变时间分区并原子发布不可变版本。

同源重叠逐字段精确比较；冲突保存差异工件且默认失败。显式接受历史修订
才生成带差异摘要的新版本，旧 manifest 和内容寻址 Parquet 始终保持只读。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.quality.feed_validation import (
    daily_calendar_gaps,
    partition_ranges,
    validate_batch,
    validate_partition_boundaries,
)
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock

from .feeds import get_feed, register_feed_definitions


class HistoricalRevisionConflict(ValueError):
    """携带稳定错误码及完整差异工件路径，禁止静默覆盖历史。"""

    code = "HISTORICAL_REVISION_CONFLICT"

    def __init__(self, path: Path, count: int) -> None:
        """保存明确的受影响行数，完整旧值与新值留在本次证据目录。"""
        self.evidence_path = path
        super().__init__(f"{self.code}：{count} 条历史事实发生变化，详见 {path.name}")


def feed_root(settings: Settings, feed_id: str) -> Path:
    """已登记身份才能形成标准源的存储路径。"""
    get_feed(feed_id, settings)
    return settings.storage_root / "data_feeds" / feed_id


def read_partition(root: Path, entry: dict) -> pd.DataFrame:
    """仅打开清单内的内容寻址文件，同一文件句柄核验后读取。"""
    from .paths import open_verified_dataset_file

    with open_verified_dataset_file(root, entry["file"], entry["sha256"]) as handle:
        return pd.read_parquet(handle)


def _merge_rows(old: pd.DataFrame, new: pd.DataFrame, keys: list[str]):
    """比较业务字段；重新获取的时间不改写同键事实的首次可用时刻。"""
    if old.empty:
        return new, 0, []
    if set(old.columns) != set(new.columns):
        raise ValueError("FEED_SCHEMA_MISMATCH：同源批次字段集合不一致")
    before, after = old.set_index(keys), new.set_index(keys)
    common = before.index.intersection(after.index)
    columns = [
        column
        for column in new.columns
        if column not in {*keys, "retrieved_at", "available_at"}
    ]
    left, right = before.loc[common, columns], after.loc[common, columns]
    equal = left.eq(right) | (left.isna() & right.isna())
    for column in columns:
        if pd.api.types.is_float_dtype(left[column]) and pd.api.types.is_float_dtype(
            right[column]
        ):
            equal[column] = np.isclose(
                left[column].to_numpy(dtype=float, na_value=np.nan),
                right[column].to_numpy(dtype=float, na_value=np.nan),
                rtol=1e-10,
                atol=1e-12,
                equal_nan=True,
            )
    # 只取一次冲突子集，避免对百万行复合索引逐笔重复定位。
    mask = ~equal.all(axis=1)
    bad_keys = equal.index[mask]
    differences = []
    if len(bad_keys):
        for key, flags, prior, current in zip(
            bad_keys,
            equal.loc[mask].to_dict("records"),
            left.loc[mask].to_dict("records"),
            right.loc[mask].to_dict("records"),
            strict=True,
        ):
            changed = [column for column in columns if not flags[column]]
            differences.append(
                {
                    "key": list(key) if isinstance(key, tuple) else [key],
                    "before": {c: prior[c] for c in changed},
                    "after": {c: current[c] for c in changed},
                }
            )
    appended = new.loc[~after.index.isin(common)].copy()
    retained = old.loc[~before.index.isin(bad_keys)].copy()
    replacements = new.loc[after.index.isin(bad_keys)].copy()
    merged = pd.concat([retained, appended, replacements], ignore_index=True)
    return merged.sort_values(keys).reset_index(drop=True), len(common), differences


def merge_feed(
    settings: Settings,
    feed_id: str,
    batch: pd.DataFrame,
    contract: dict,
    *,
    source_refs: list[dict] | None = None,
    accept_historical_revision: bool = False,
    eligibility: str = "exploration",
    registry: DataIndex | None = None,
    preserve_daily_gaps: bool = False,
    expected_parent_revision: str | None = None,
    display_metadata: dict | None = None,
) -> dict:
    """记录一次真实合并尝试，完整校验通过才发布；失败证据和退出语义保留。"""
    if display_metadata is not None and not (
        feed_id.startswith("market_watch.")
        or feed_id in {"benchmark.global_core.1d", "eastmoney.cn_core.1d"}
    ):
        raise ValueError("逐标的水位只适用于展示数据源")
    registry = registry or DataIndex(settings)
    register_feed_definitions(registry)
    definition = get_feed(feed_id, settings)
    store = DataOpsStore(settings)
    run_id = "merge-" + uuid4().hex
    evidence = settings.storage_root / "data_ops/runs" / run_id
    evidence.mkdir(parents=True)
    store.record_run_start(
        run_id,
        "feed:" + feed_id,
        pipeline_id=None,
        source_id=definition.provider,
        trigger="manual",
        target_date=None,
        metadata={
            "feed_id": feed_id,
            "accept_historical_revision": accept_historical_revision,
            "preserve_daily_gaps": preserve_daily_gaps,
            "source_refs": source_refs or [],
            "scope": {
                "symbols": sorted(set(batch["symbol"].astype(str))),
                "start": str(batch["timestamp"].min()),
                "end": str(batch["timestamp"].max()),
            }
            if {"symbol", "timestamp"} <= set(batch.columns) and not batch.empty
            else None,
        },
    )
    try:
        if eligibility not in {"none", "exploration", "research"}:
            raise ValueError("数据用途资格无法识别")
        if preserve_daily_gaps and (
            definition.frequency != "1d"
            or definition.data_kind != "equity_bars"
            or eligibility == "research"
        ):
            raise ValueError("保留日线缺口只允许股票日线探索源，研究资格须另行核验")
        frame = validate_batch(
            definition, batch, contract, preserve_daily_gaps=preserve_daily_gaps
        )
        root = feed_root(settings, feed_id)
        with exclusive_lock(root / "merge.lock", wait=True):
            result = _publish(
                registry,
                definition,
                frame,
                evidence,
                source_refs or [],
                accept_historical_revision,
                eligibility,
                preserve_daily_gaps,
                expected_parent_revision,
                display_metadata,
            )
        store.record_run_success(run_id, result["revision"])
        return {**result, "run_id": run_id}
    except Exception as error:
        from qrs.data.quality.error_classifier import classify_data_error

        failure = classify_data_error(error)
        witness = evidence / "failure.json"
        write_json(witness, {"error_type": type(error).__name__, "message": str(error)})
        if hasattr(error, "source_evidence"):
            witness = evidence / "quality_report.json"
            write_json(witness, {"status": "failed", **error.source_evidence})
        path = getattr(error, "evidence_path", witness)
        store.record_run_failure(
            run_id,
            getattr(error, "code", failure.code),
            failure.summary,
            evidence_path=str(path.relative_to(settings.storage_root)),
            next_retry_at=None,
        )
        raise


def _publish(
    registry,
    definition,
    frame,
    evidence,
    source_refs,
    accept_revision,
    eligibility,
    preserve_daily_gaps=False,
    expected_parent_revision=None,
    display_metadata=None,
):
    """在同源独占锁内检查父版、逐分区合并并提交事实与可重建索引。"""
    root = feed_root(registry.settings, definition.feed_id)
    versions = registry._rows(
        "SELECT * FROM feed_revisions WHERE feed_id=? AND storage_kind='partitioned' "
        "ORDER BY created_at DESC LIMIT 1",
        (definition.feed_id,),
    )
    if expected_parent_revision is not None and (
        not versions or versions[0]["revision"] != expected_parent_revision
    ):
        raise ValueError("标准源父版本已变化，先重新审阅本次候选")
    if (
        versions
        and sha256_file(Path(versions[0]["path"]) / "manifest.json")
        != versions[0]["manifest_sha256"]
    ):
        raise ValueError("父版本清单摘要不一致")
    parent = (
        read_json(Path(versions[0]["path"]) / "manifest.json") if versions else None
    )
    if parent and parent["contract"] != definition.contract():
        raise ValueError("FEED_CONTRACT_MISMATCH：父版本口径与当前定义不一致")
    if parent and parent.get("calendar_gaps") and not preserve_daily_gaps:
        raise ValueError(
            "FEED_MISSING_SESSIONS：父版本含明确缺口，须声明保留并由消费方核验"
        )
    partitions = (
        {entry["partition"]: entry for entry in parent["partitions"]} if parent else {}
    )
    pattern = "%Y-%m" if definition.partition_granularity == "month" else "%Y"
    groups = frame.groupby(
        frame.timestamp.dt.tz_convert(definition.timezone).dt.strftime(pattern),
        sort=True,
    )
    original_partitions = partitions.copy()
    added_rows = overlap = changed_rows = reused = 0
    old_symbols = set(parent["symbols"]) if parent else set()
    differences = []
    for name, new in groups:
        entry = partitions.get(name)
        old = read_partition(root, entry) if entry else pd.DataFrame()
        if display_metadata is not None and not old.empty:
            from .canonical_schema import coerce_ohlcv_frame

            old = coerce_ohlcv_frame(old, definition)
            if "provider_used" in new and "provider_used" not in old:
                old["provider_used"] = definition.provider
        merged, common, changes = _merge_rows(old, new, list(definition.key_columns))
        overlap += common
        added_rows += len(new) - common
        changed_rows += len(changes)
        differences.extend(changes)
        if changes:
            write_json(
                evidence / "historical-conflicts.json",
                {
                    "code": HistoricalRevisionConflict.code,
                    "changes": json.loads(
                        pd.Series(differences).to_json(
                            orient="values", date_format="iso"
                        )
                    ),
                },
            )
            if not accept_revision:
                raise HistoricalRevisionConflict(
                    evidence / "historical-conflicts.json", len(differences)
                )
        if entry and len(merged) == len(old) and not changes:
            reused += 1
            continue
        merged = validate_batch(
            definition,
            merged,
            definition.contract(),
            preserve_daily_gaps=preserve_daily_gaps,
        )
        objects = root / "objects"
        objects.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=objects, suffix=".parquet", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
        try:
            merged.to_parquet(temporary_path, index=False, compression="zstd")
            digest = sha256_file(temporary_path)
            destination = objects / (digest + ".parquet")
            if destination.exists():
                if sha256_file(destination) != digest:
                    raise ValueError("标准源既有分区摘要损坏")
            else:
                os.link(temporary_path, destination)
            partitions[name] = {
                "partition": name,
                "file": str(destination.relative_to(root)),
                "sha256": digest,
                "rows": len(merged),
                "start": merged.timestamp.min().isoformat(),
                "last": merged.timestamp.max().isoformat(),
                "symbols": sorted(merged.symbol.unique()),
                "symbol_ranges": partition_ranges(definition, merged),
            }
            if preserve_daily_gaps:
                partitions[name]["calendar_gaps"] = daily_calendar_gaps(
                    definition, merged
                )
        finally:
            temporary_path.unlink(missing_ok=True)
    gaps = validate_partition_boundaries(
        definition, list(partitions.values()), preserve_daily_gaps=preserve_daily_gaps
    )
    gaps.extend(
        gap for entry in partitions.values() for gap in entry.get("calendar_gaps", [])
    )
    summary = {
        "added_rows": added_rows,
        "added_subjects": len(set(frame.symbol) - old_symbols),
        "overlap_rows": overlap,
        "changed_rows": changed_rows,
        "reused_partitions": (len(partitions) - len(groups)) + reused,
        "reused_bytes": sum(
            (root / entry["file"]).stat().st_size
            for name, entry in original_partitions.items()
            if partitions.get(name, {}).get("sha256") == entry["sha256"]
        ),
    }
    if preserve_daily_gaps:
        summary["calendar_gap_count"] = sum(
            len(item["missing_sessions"]) for item in gaps
        )
    if (
        parent
        and not added_rows
        and not changed_rows
        and (parent.get("preserve_daily_gaps", False) == preserve_daily_gaps)
        and (
            display_metadata is None
            or all(parent.get(k) == v for k, v in display_metadata.items())
        )
    ):
        return {
            "feed_id": definition.feed_id,
            "revision": parent["revision"],
            "idempotent": True,
            **summary,
        }
    identity = {
        "feed_id": definition.feed_id,
        "contract": definition.contract(),
        "parent_revision": parent["revision"] if parent else None,
        "partitions": sorted(partitions.values(), key=lambda item: item["partition"]),
        "source_refs": source_refs,
    }
    if display_metadata is not None:
        if set(display_metadata) - {"symbol_freshness", "provider_boundaries"}:
            raise ValueError("展示元数据含未声明字段")
        identity.update(display_metadata)
    if preserve_daily_gaps:
        identity.update(preserve_daily_gaps=True, calendar_gaps=gaps)
    revision = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    manifest = {
        "schema_version": "data-feed-1.0",
        "source_id": "data_feed",
        "dataset_id": definition.feed_id,
        **identity,
        "revision": revision,
        "created_at": datetime.now(UTC).isoformat(),
        "symbols": sorted(old_symbols | set(frame.symbol)),
        "merge_summary": summary,
        "audit_state": "passed",
        "eligibility": eligibility,
    }
    ranges = [
        item
        for entry in partitions.values()
        for item in entry["symbol_ranges"].values()
    ]
    manifest["start"] = min(item["first"] for item in ranges)
    manifest["end_exclusive"] = (
        pd.Timestamp(max(item["last"] for item in ranges)).date() + timedelta(days=1)
    ).isoformat()
    manifest["row_count"] = sum(item["rows"] for item in partitions.values())
    manifest["subject_count"] = len(manifest["symbols"])
    manifest["historical_changes"] = json.loads(
        pd.Series(differences).to_json(orient="values", date_format="iso")
    )
    versions_root = root / "revisions"
    versions_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=versions_root) as temporary:
        staged = Path(temporary) / revision
        staged.mkdir()
        write_json(staged / "manifest.json", manifest)
        write_json(
            staged / "quality_report.json",
            {
                "source_id": "data_feed",
                "dataset_id": definition.feed_id,
                "revision": revision,
                "status": "passed",
                "manifest_sha256": sha256_file(staged / "manifest.json"),
                "research_ready": eligibility == "research",
                "exploration_ready": eligibility in {"research", "exploration"},
                "availability_verified": False,
                "scope": "feed_validate_merge",
                "rows": manifest["row_count"],
                "coverage_state": "gapped" if gaps else "complete",
                "calendar_gap_count": sum(
                    len(item["missing_sessions"]) for item in gaps
                ),
            },
        )
        staged.rename(versions_root / revision)
    from .feed_index import register_revision

    register_revision(registry, manifest, versions_root / revision)
    return {
        "feed_id": definition.feed_id,
        "revision": revision,
        "idempotent": False,
        **summary,
    }
