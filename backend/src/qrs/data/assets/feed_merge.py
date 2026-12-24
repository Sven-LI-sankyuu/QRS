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

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.quality.feed_validation import (
    partition_ranges,
    validate_batch,
    validate_partition_boundaries,
)
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock

from .access import authorization_scope, check_feed_access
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


def read_partition(root: Path, entry: dict, **selection) -> pd.DataFrame:
    """按内容核验后读取所需事实，默认只返回当前有效值。"""
    from .feed_batches import partition_frame

    return partition_frame(root, entry, **selection)


def _merge_rows(
    old: pd.DataFrame, new: pd.DataFrame, keys: list[str], *, correct_available_at=False
):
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
        if column not in {*keys, "retrieved_at"}
        and (column != "available_at" or correct_available_at)
    ]
    left, right = before.loc[common, columns], after.loc[common, columns]
    equal = left.eq(right) | (left.isna() & right.isna())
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
    coverage_windows: list[dict] | None = None,
    availability_correction: str | None = None,
    availability_correction_revision: str | None = None,
    missing_only: bool = False,
) -> dict:
    """记录一次真实合并尝试，完整校验通过才发布；失败证据和退出语义保留。"""
    if display_metadata is not None and not (
        feed_id.startswith("market_watch.")
        or feed_id in {"benchmark.global_core.1d", "eastmoney.cn_core.1d"}
    ):
        raise ValueError("逐标的水位只适用于展示数据源")
    if missing_only and (
        accept_historical_revision or availability_correction is not None
    ):
        raise ValueError("按缺口发布不能同时请求历史修订")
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
        check_feed_access(
            settings, feed_id, "acquire", symbols=sorted(set(batch.symbol))
        )
        if availability_correction is not None and (
            not availability_correction.strip() or not accept_historical_revision
        ):
            raise ValueError("时间纠错须提供证据说明并显式接受历史修订")
        if (availability_correction is None) != (
            availability_correction_revision is None
        ):
            raise ValueError("时间纠错须同时指定证据说明和被纠正的发布版本")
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
            check_feed_access(
                settings, feed_id, "acquire", symbols=sorted(set(batch.symbol))
            )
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
                coverage_windows,
                availability_correction,
                availability_correction_revision,
                missing_only,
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
    coverage_windows=None,
    availability_correction=None,
    availability_correction_revision=None,
    missing_only=False,
):
    """在同源独占锁内检查父版、逐分区合并并提交事实与可重建索引。"""
    root = feed_root(registry.settings, definition.feed_id)
    from .feed_index import publication_versions, recover_publication

    recover_publication(registry, definition.feed_id)
    versions = publication_versions(registry, definition.feed_id)[:1]
    scope = authorization_scope(registry.settings, definition.feed_id)
    if any(ref.get("authorization_scope") not in {None, scope} for ref in source_refs):
        raise PermissionError("采集原件属于其他授权范围，禁止跨范围发布")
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
    if parent and versions[0]["audit_state"] != "passed":
        raise ValueError("父版本审计未通过，禁止继承其数据")
    if parent and parent["contract"] != definition.contract():
        raise ValueError("FEED_CONTRACT_MISMATCH：父版本口径与当前定义不一致")
    publication_preflight(registry, definition.feed_id, sorted(set(frame.symbol)))
    proof = dict(authorization_scope=scope, source_refs=source_refs)
    check_feed_access(
        registry.settings,
        definition.feed_id,
        "derive",
        manifest=proof,
        symbols=sorted(set(frame.symbol)),
    )
    if parent and parent.get("calendar_gaps") and not preserve_daily_gaps:
        raise ValueError(
            "FEED_MISSING_SESSIONS：父版本含明确缺口，须声明保留并由消费方核验"
        )
    old_symbols = set(parent["symbols"]) if parent else set()
    windows = None
    if coverage_windows is None and parent and "coverage_windows" in parent:
        coverage_windows = [
            {
                "symbol": symbol,
                "start": bounds["first"],
                "end_exclusive": str(
                    pd.Timestamp(bounds["last"]).date() + timedelta(days=1)
                ),
            }
            for symbol, bounds in partition_ranges(definition, frame).items()
        ]
    if coverage_windows is not None:
        from qrs.data.quality.feed_validation import merge_coverage_windows

        windows = merge_coverage_windows(definition, parent, coverage_windows, frame)
    from .feed_batches import merge_batches

    entries, stats, differences, publication = merge_batches(
        registry,
        definition,
        parent,
        frame,
        evidence,
        source_refs,
        eligibility,
        accept_revision,
        correction=availability_correction,
        correction_revision=availability_correction_revision,
        display=display_metadata is not None,
        missing_only=missing_only,
    )
    partitions = {entry["partition"]: entry for entry in entries}
    added_rows, overlap, changed_rows = (
        stats[key] for key in ("added_rows", "overlap_rows", "changed_rows")
    )
    original_partitions = {
        entry["partition"]: entry for entry in (parent or {}).get("partitions", [])
    }
    gaps = (
        []
        if windows is not None
        else validate_partition_boundaries(
            definition,
            [entry for entry in partitions.values() if entry["rows"]],
            preserve_daily_gaps=preserve_daily_gaps,
        )
    )
    gaps.extend(
        gap for entry in partitions.values() for gap in entry.get("calendar_gaps", [])
    )
    summary = {
        "added_rows": added_rows,
        "added_subjects": len(set(frame.symbol) - old_symbols),
        "overlap_rows": overlap,
        "changed_rows": changed_rows,
        "reused_partitions": sum(
            entry["sha256"] in {item["sha256"] for item in partitions.values()}
            for entry in original_partitions.values()
        ),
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
        "partitions": sorted(
            partitions.values(),
            key=lambda item: (item.get("publication_order", 0), item["partition"]),
        ),
        "source_refs": source_refs,
        "fact_batches": True,
        "publication_id": publication,
        "batch_eligibility": eligibility,
        "authorization_scope": scope,
    }
    if windows is not None:
        identity["coverage_windows"] = windows
    if availability_correction is not None:
        identity["availability_correction"] = availability_correction
    rank = {"none": 0, "exploration": 1, "research": 2}
    eligibility = min(
        (entry["eligibility"] for entry in entries if entry["rows"]), key=rank.get
    )
    if availability_correction_revision is not None:
        identity["availability_correction_revision"] = availability_correction_revision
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
        atomic_json(staged / "manifest.json", manifest)
        atomic_json(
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
        from .feed_index import register_revision

        with exclusive_lock(root / "lifecycle.lock", wait=True):
            check_feed_access(
                registry.settings,
                definition.feed_id,
                "acquire",
                symbols=sorted(set(frame.symbol)),
            )
            if authorization_scope(registry.settings, definition.feed_id) != scope:
                raise PermissionError("发布期间授权范围已变化，须重新准备")
            check_feed_access(
                registry.settings,
                definition.feed_id,
                "derive",
                manifest=proof,
                symbols=sorted(set(frame.symbol)),
            )
            journal = root / "publication.json"
            atomic_json(
                journal,
                {
                    "revision": revision,
                    "manifest_sha256": sha256_file(staged / "manifest.json"),
                    "run_id": evidence.name,
                    "authorization_scope": scope,
                },
            )
            staged.rename(versions_root / revision)
            directory = os.open(versions_root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            register_revision(registry, manifest, versions_root / revision)
            journal.unlink()
    return {
        "feed_id": definition.feed_id,
        "revision": revision,
        "idempotent": False,
        **summary,
    }


def publication_preflight(registry, feed_id, symbols):
    """获取前核对本范围发布头与可写资格，旧混合分区无法隔离时零请求停止。"""
    from .access import access_rule
    from .feed_evidence import feed_manifest
    from .feed_index import publication_versions

    check_feed_access(registry.settings, feed_id, "acquire", symbols=symbols)
    check_feed_access(registry.settings, feed_id, "derive", symbols=symbols)
    candidates = publication_versions(registry, feed_id)
    if not candidates:
        return None
    manifest = feed_manifest(candidates[0])
    definition = get_feed(feed_id, registry.settings)
    if (
        manifest["contract"] != definition.contract()
        or manifest["audit_state"] != "passed"
    ):
        raise ValueError("已有发布头的合同或审计不支持本次写入")
    if not manifest.get("fact_batches"):
        rule = access_rule(registry.settings, feed_id)
        if rule.symbols is not None and not set(manifest["symbols"]) <= set(
            rule.symbols
        ):
            raise PermissionError("旧混合分区尚未按批次隔离，须先由完整授权维护者迁移")
        check_feed_access(
            registry.settings,
            feed_id,
            "derive",
            manifest=manifest,
            symbols=manifest["symbols"],
        )
    return manifest
