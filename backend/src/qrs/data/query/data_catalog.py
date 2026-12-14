"""从数据清单和审计事实生成数据页视图，不读取全量行情或触发来源请求。"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any, BinaryIO

import pandas as pd
import pyarrow.parquet as pq

from qrs.config import Settings
from qrs.data.assets.catalog_contracts import Eligibility, read_data_kind
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.pipelines.acquisition_status import acquisition_status
from qrs.data.pipelines.ingestion import (
    SNAPSHOT_SCHEMA,
    inspect_snapshot,
    open_verified_chunk_table,
)
from qrs.data.quality.audit_status import AuditStatus, audit_status
from qrs.data.transport.provider_transport import credentials, redact_provider_text
from qrs.io import FileIdentity, file_identity, read_json, sha256_file

type MetadataIdentity = tuple[FileIdentity, FileIdentity | None]
type CatalogEntry = tuple[dict[str, Any], MetadataIdentity, dict[str, Any]]


def _metadata_identity(path: Path) -> MetadataIdentity:
    """报告到达、撤回、重审或清单变化均改变目录身份。"""
    manifest = file_identity(path / "manifest.json")
    try:
        quality = file_identity(path / "quality_report.json")
    except FileNotFoundError:
        quality = None
    return manifest, quality


class DataCatalog:
    """同一查询进程复用身份未变化的审计目录，样本单独核验。"""

    def __init__(self) -> None:
        """目录缓存仅覆盖此前核验过的登记版本。"""
        self._lock = RLock()
        self._cached: dict[Path, CatalogEntry] = {}

    def summaries(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """复用未改变的版本，发生重审时在同次请求读取新结果。"""
        with self._lock:
            current = {}
            for row in rows:
                path = Path(row["path"])
                for _ in range(2):
                    identity = _metadata_identity(path)
                    cached = self._cached.get(path)
                    if cached is not None and cached[:2] == (row, identity):
                        break
                    summary = dataset_summary(row)
                    if _metadata_identity(path) == identity:
                        cached = (row, identity, summary)
                        break
                else:
                    raise ValueError(
                        f"版本 {row['revision']} 审计资料正在更新，请重新读取"
                    )
                current[path] = cached
            self._cached = current
            return [cached[2] for cached in current.values()]


def dataset_summary(row: dict[str, Any]) -> dict[str, Any]:
    """合并索引与 manifest，明确区分请求区间、审计状态和研究资格。"""
    path = Path(row["path"])
    manifest = read_json(path / "manifest.json")
    if any(
        row[key] != manifest[key] for key in ("source_id", "dataset_id", "revision")
    ):
        raise ValueError("数据索引与 manifest 身份不一致")
    quality_path = path / "quality_report.json"
    quality = read_json(quality_path) if quality_path.is_file() else None
    snapshot = manifest.get("schema_version") == SNAPSHOT_SCHEMA
    identity = (
        ("source_id", "dataset_id", "revision")
        if snapshot
        else ("dataset_id", "revision")
    )
    if quality is not None and any(
        quality.get(key) != manifest[key] for key in identity
    ):
        raise ValueError("数据清单与质量报告身份不一致")
    raw_status = None
    if quality is not None:
        if not isinstance(quality.get("status"), str):
            raise ValueError("数据质量报告缺少有效审计状态")
        raw_status = quality["status"]
        digest = quality.get("manifest_sha256")
        if (snapshot or digest is not None) and digest != sha256_file(
            path / "manifest.json"
        ):
            raise ValueError("数据版本审计报告与 manifest 摘要不一致")
    quality = quality or {}
    request = manifest.get("request", manifest.get("data", {}))
    query = request.get("query", request)
    subjects = manifest.get(
        "symbols", query.get("symbols", query.get("series_ids", query.get("ciks", [])))
    )
    if query.get("kind") == "sec_industry":
        subjects = [item["instrument_id"] for item in query["issuers"]]
    try:
        status = audit_status(raw_status)
    except ValueError as exc:
        raise ValueError(
            f"版本 {row['revision']} 审计状态无法识别: {raw_status!r}"
        ) from exc
    supported_legacy = row["source_id"] in {
        "yahoo_finance",
        "benchmark_library",
        "factor_values",
    }
    ready = status is AuditStatus.PASSED and (
        quality.get("research_ready", False) is True if snapshot else supported_legacy
    )
    return {
        **{
            key: row[key]
            for key in ("source_id", "dataset_id", "revision", "status", "created_at")
        },
        "status": status,
        "status_raw": raw_status,
        "description": request.get("description", manifest.get("description", "")),
        "data_kind": "commodity_bars"
        if manifest["source_id"] == "benchmark_library"
        and manifest["dataset_id"] == "commodity-market-watch-1d"
        else manifest.get("data_kind", manifest.get("data_type", "equity_bars")),
        "research_ready": ready,
        "exploration_ready": status is AuditStatus.PASSED
        and quality.get("exploration_ready") is True,
        "quality_scope": quality.get(
            "scope", "legacy_dataset" if quality else "pending"
        ),
        "availability_policy": quality.get(
            "research_availability_policy",
            "需按实验合同验证" if ready else "retrieved_at" if snapshot else "未知",
        ),
        "availability_verified": quality.get("availability_verified", False),
        "price_adjustment": quality.get(
            "price_adjustment", "total_return" if supported_legacy else None
        ),
        "start": query.get("start", query.get("start_inclusive")),
        "end_exclusive": query.get("end_exclusive"),
        "frequency": query.get("interval", query.get("frequency")),
        "subject_count": len(subjects),
        "subjects": subjects,
        "row_count": manifest.get(
            "row_count", sum(item.get("rows", 0) for item in manifest.get("files", []))
        ),
        "parent_revision": manifest.get("parent_revision"),
        "parent_dataset_id": manifest.get("parent_dataset_id"),
        "completed_at": manifest.get("completed_at", manifest["created_at"]),
        "update_mode": manifest.get("update_mode", "full_snapshot"),
        "limitations": quality.get("limitations", []),
        "errors": quality.get("errors", []),
        "time_precision": quality.get("time_precision"),
        "mapping_version": manifest.get("mapping_version"),
        "historical_vintages": manifest.get("historical_vintages", False),
        "unmapped_symbols": quality.get("unmapped_symbols", {}),
        "financial_coverage": [
            {
                key: item[key]
                for key in (
                    "cik",
                    "filings",
                    "documents",
                    "metrics",
                    "core_facts_checked",
                    "core_facts_matched",
                )
            }
            for item in quality.get("issuer_coverage", [])
        ],
    }


def ingestion_summaries(
    settings: Settings, registered: Iterable[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """展示获取尝试和严格匹配的后续正式结果，不推断任务正在运行。"""
    result = []
    secrets = credentials(settings)
    paths: set[Path] = set()
    for path in settings.data_sources_root.glob(
        "*/datasets/*/.staging/*/progress.json"
    ):
        paths.add(path.parent)
    registered = list(registered)
    paths.update(
        Path(row["path"])
        for row in registered
        if (Path(row["path"]) / "failure.json").is_file()
    )
    known = set()
    for path in sorted(paths):
        try:
            state = acquisition_status(path)
        except FileNotFoundError:
            # 获取完成时，整个暂存目录会原子移入正式版本目录。
            published = path.parents[1] / "revisions" / path.name
            state = acquisition_status(published)
        identity = (state["source_id"], state["dataset_id"], state["revision"])
        if identity in known:
            continue
        known.add(identity)
        failure = state["last_failure"]
        if failure is not None:
            failure["error"] = redact_provider_text(failure["error"], secrets)
        state["later_result"] = None
        result.append(state)

    failed = {
        (state["source_id"], state["dataset_id"], state["request_hash"])
        for state in result
        if state["last_failure"] is not None
    }
    candidates = {(source, dataset) for source, dataset, _ in failed}
    later = {}
    for row in registered:
        if (row["source_id"], row["dataset_id"]) not in candidates:
            continue
        path = Path(row["path"])
        manifest = read_json(path / "manifest.json")
        key = (row["source_id"], row["dataset_id"], manifest.get("request_hash"))
        if key not in failed or manifest.get("schema_version") != SNAPSHOT_SCHEMA:
            continue
        if dataset_summary(row)["status"] != AuditStatus.PASSED:
            continue
        state = acquisition_status(path)
        stamp = datetime.fromisoformat(state["completed_at"])
        if key not in later or stamp > later[key][0]:
            later[key] = (stamp, state["revision"], state["completed_at"])

    for state in result:
        failure = state["last_failure"]
        key = (state["source_id"], state["dataset_id"], state["request_hash"])
        version = later.get(key)
        if failure and version and version[0] > datetime.fromisoformat(failure["at"]):
            state["later_result"] = {"revision": version[1], "completed_at": version[2]}
    return sorted(
        result,
        key=lambda item: datetime.fromisoformat(item["created_at"]),
        reverse=True,
    )


def dataset_sample(row: dict[str, Any]) -> dict[str, Any]:
    """读取已登记且审计通过版本的前十行，声明样本不代表统计汇总。"""
    path = Path(row["path"])
    try:
        identity = _metadata_identity(path)
        if dataset_summary(row)["status"] != AuditStatus.PASSED:
            raise ValueError("样本预览要求先通过数据审计")
        manifest = read_json(path / "manifest.json")
        records = _sample_rows(path, manifest)
        if _metadata_identity(path) != identity:
            raise ValueError("读取期间数据清单或审计报告变化")
    except (ValueError, KeyError, FileNotFoundError) as exc:
        detail = str(exc) if not isinstance(exc, FileNotFoundError) else "版本清单缺失"
        raise ValueError(f"版本 {row['revision']} 的样本校验失败: {detail}") from exc
    return {"rows": records, "limit": 10, "scope": "first_rows"}


def _sample_rows(path: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """仅核对并开启预览实际使用的表文件。"""
    if manifest.get("schema_version") == SNAPSHOT_SCHEMA:
        if manifest["request"]["query"]["kind"] != "sec_financial":
            return inspect_snapshot(path, 10)["sample"]
        records = []
        for entry in manifest["entries"]:
            with open_verified_chunk_table(path, entry, ".metrics") as file:
                records.extend(_table_preview(file, ".parquet", 10 - len(records)))
            if len(records) >= 10:
                break
        return records
    entry = manifest["files"][0]
    name = entry.get("file", entry.get("path"))
    if not isinstance(name, str) or not name or entry.get("path", name) != name:
        raise ValueError("样本清单缺少唯一有效的文件名")
    with open_verified_dataset_file(path, name, entry["sha256"]) as file:
        return _table_preview(file, Path(name).suffix, 10)


def _table_preview(file: BinaryIO, suffix: str, limit: int) -> list[dict[str, Any]]:
    """返回有界样本，保留时间与空值的 JSON 表达。"""
    if suffix == ".parquet":
        batch = next(pq.ParquetFile(file).iter_batches(batch_size=limit), None)
        frame = batch.to_pandas() if batch is not None else pd.DataFrame()
    else:
        frame = pd.read_csv(file, nrows=limit)
    return json.loads(frame.to_json(orient="records", date_format="iso"))


def dataset_projection(detail: dict[str, Any]) -> dict[str, Any]:
    """生成无主体清单、无审计明细的轻量目录项。"""
    eligibility = (
        Eligibility.RESEARCH
        if detail["research_ready"]
        else Eligibility.EXPLORATION
        if detail["exploration_ready"]
        else Eligibility.NONE
    )
    return {
        key: detail[key]
        for key in (
            "source_id",
            "dataset_id",
            "revision",
            "created_at",
            "start",
            "end_exclusive",
            "frequency",
            "subject_count",
            "row_count",
            "completed_at",
        )
    } | {
        "audit_state": str(detail["status"]),
        "eligibility": eligibility,
        "data_kind": read_data_kind(detail["data_kind"]),
        "asset_layer": "derived"
        if detail["source_id"] in {"derived", "factor_values"}
        else "legacy_slices",
    }


def dataset_detail(row: dict[str, Any]) -> dict[str, Any]:
    """抽屉按需读取完整主体、用途限制、质量报告和真实更新能力。"""
    from qrs.data.sources.registry import list_data_sources

    detail = dataset_summary(row)
    projection = dataset_projection(detail)
    capabilities = {source.source_id: source for source in list_data_sources()}
    source = capabilities[row["source_id"]]
    return (
        {
            key: value
            for key, value in detail.items()
            if key not in {"status", "research_ready", "exploration_ready", "data_kind"}
        }
        | projection
        | {
            "supports_incremental_update": source.supports_incremental_update
            and projection["eligibility"] == Eligibility.RESEARCH,
        }
    )


def catalog_item(row, *, expected=None):
    """校验当前原件与调用方声明。目录缓存仅用于非登记读取。"""
    path = Path(row["path"])
    before = _metadata_identity(path)
    identity = "data-catalog-2:" + json.dumps(before)
    if (
        expected is None
        and row.get("list_json")
        and row.get("metadata_identity") == identity
    ):
        return None
    if expected is not None:
        manifest = read_json(path / "manifest.json")
        if manifest != json.loads(json.dumps(expected, default=str)):
            raise ValueError("登记清单与发布原件不一致")
    detail = dataset_summary(row)
    payload = dataset_projection(detail)
    if (
        expected is not None
        and row["status"] == "passed"
        and (before[1] or manifest.get("schema_version") == SNAPSHOT_SCHEMA)
        and payload["audit_state"] != "passed"
    ):
        raise ValueError("数据来源未通过审计")
    if _metadata_identity(path) != before:
        raise ValueError("数据清单在目录构建期间变化")
    return payload, identity
