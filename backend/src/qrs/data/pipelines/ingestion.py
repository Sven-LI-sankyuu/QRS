"""管理外部来源快照的分块获取、断点恢复、不可变发布和显式审计。

暂存状态只描述获取进度；全部块完成后才原子发布为 Dataset Revision。
通用审计检查来源事实完整性，已实现的研究类型追加专用语义审计并单列资格。
"""

from __future__ import annotations

import gzip
import importlib.metadata
import json
import logging
import os
import secrets as random_secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, ExitStack
from contextvars import copy_context
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, BinaryIO

import pandas as pd
import pyarrow.parquet as pq
from pydantic import TypeAdapter

from qrs.config import Settings
from qrs.data.assets.catalog_contracts import DataKind
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.pipelines.timing import record_chunks, stage
from qrs.data.quality.audit_status import AuditStatus
from qrs.data.sources.provider_contracts import (
    PROVIDER_CAPABILITIES,
    AlpacaBarsQuery,
    AlpacaWindowBarsQuery,
    FredHistoryQuery,
    IngestRequest,
    MassiveNewsQuery,
    MassiveSecurityMasterQuery,
    MassiveTickerDetailsQuery,
    OpenBBEquityQuery,
    RequestChunk,
    SafeId,
    SecFinancialQuery,
    SecIndustryQuery,
    ingestion_request_hash,
    plan_chunks,
)
from qrs.data.sources.providers import (
    fetch_alpaca_daily_batch,
    fetch_chunk,
    normalize_chunk,
    provider_versions,
)
from qrs.data.transport.provider_transport import (
    AlpacaUnavailable,
    credentials,
    safe_error,
)
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock

from .acquisition_status import AcquisitionStatus, acquisition_status

SNAPSHOT_SCHEMA = "provider-snapshot-1.0"
ALPACA_BATCH_FETCH_WORKERS = 8


def retain_raw_response(settings, feed_id, body, metadata):
    """按授权范围和内容留存一次原件；具体请求证据由发布清单引用。"""
    import hashlib
    import tempfile

    from qrs.data.assets.access import authorization_scope

    recorded_scope = authorization_scope(settings, feed_id)
    scope = hashlib.sha256(recorded_scope.encode()).hexdigest()[:16]
    digest = hashlib.sha256(body).hexdigest()
    root = settings.storage_root / "source_evidence" / scope
    root.mkdir(parents=True, exist_ok=True)
    path = root / (digest + ".raw")
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(body)
    try:
        try:
            os.link(temporary, path)
        except FileExistsError:
            if sha256_file(path) != digest:
                raise ValueError("来源原件摘要不符") from None
    finally:
        temporary.unlink(missing_ok=True)
    return {
        **metadata,
        "raw_path": str(path.relative_to(settings.storage_root)),
        "sha256": digest,
        "bytes": len(body),
        "authorization_scope": recorded_scope,
    }


def _pipeline_identity(
    source: str,
    *,
    official_fred: bool = False,
    official_sec: bool = False,
    alpaca_window: bool = False,
) -> dict[str, Any]:
    """固定获取和转换代码、依赖，避免跨版本恢复混合生成结果。"""
    files = [
        "data/sources/provider_contracts.py",
        "data/transport/provider_transport.py",
        "data/sources/providers.py",
        "data/pipelines/ingestion.py",
        "data/sources/multi/openbb/openbb_daily.py",
        "data/sources/multi/openbb/openbb_worker.py",
        "data/sources/us/fred/fred.py",
        "data/sources/us/fred/fred_updates.py",
    ]
    if source == "massive":
        files.extend(
            [
                "data/sources/us/massive/massive.py",
                "data/sources/us/massive/massive_update.py",
            ]
        )
    if alpaca_window:
        files.append("data/sources/us/alpaca/windows.py")
    if source == "deribit":
        files.extend(
            ["data/sources/crypto/deribit/deribit.py", "data/instruments/options.py"]
        )
    if source == "ibkr":
        files.extend(
            [
                "data/sources/multi/ibkr/ibkr.py",
                "data/sources/us/massive/massive.py",
                "data/instruments/instruments.py",
                "brokers/adapters/ibkr/broker.py",
                "brokers/adapters/ibkr/market.py",
                "brokers/adapters/ibkr/ibkr.py",
                "brokers/adapters/ibkr/persistence.py",
                "brokers/accounts/environment.py",
                "io.py",
            ]
        )
    if official_sec:
        files.extend(
            [
                "data/sources/us/sec/sec.py",
                "data/sources/us/sec/sec_transport.py",
                "data/sources/us/sec/sec_documents.py",
                "data/research/sec_read.py",
                "data/sources/us/sec/sec_updates.py",
                "data/sources/us/sec/sec_industry.py",
            ]
        )
    versions = provider_versions(
        source, official_fred=official_fred, official_sec=official_sec
    )
    versions.update(
        {name: importlib.metadata.version(name) for name in ("pandas", "pyarrow")}
    )
    return {
        "files": {
            name: sha256_file(Path(__file__).parents[2] / name) for name in files
        },
        "packages": versions,
    }


def _paths(
    settings: Settings, request: IngestRequest, revision: str
) -> tuple[Path, Path]:
    """检查外部身份后构造暂存和正式目录，禁止路径穿越。"""
    TypeAdapter(SafeId).validate_python(revision)
    root = (
        settings.data_sources_root / request.source_id / "datasets" / request.dataset_id
    )
    return root / ".staging" / revision, root / "revisions" / revision


def preview_ingestion(request: IngestRequest) -> dict[str, Any]:
    """离线展示完整分块计划和基础耗时估算，不消耗供应商额度。"""
    chunks = plan_chunks(request)
    return {
        "source_id": request.source_id,
        "dataset_id": request.dataset_id,
        "request_hash": ingestion_request_hash(request.model_dump(mode="json")),
        "chunk_count": len(chunks),
        "chunks": [item.model_dump(mode="json") for item in chunks],
        "estimated_request_minutes": len(chunks) * 12.1 / 60
        if request.source_id == "massive"
        else len(chunks) * 0.31 / 60
        if request.source_id == "alpaca"
        else len(chunks) * 16 / 60
        if request.source_id == "ibkr"
        else None,
        "estimate_excludes": ["pagination", "retries", "audit"],
        "capabilities": PROVIDER_CAPABILITIES[request.source_id],
    }


def _verify_files(root: Path, entry: dict[str, Any]) -> None:
    """校验已提交块的全部文件摘要，拒绝缺失、越界及被修改的块。"""
    for file in entry["files"]:
        path = root / file["path"]
        if root.resolve() not in path.resolve().parents or not path.is_file():
            raise ValueError("快照文件路径越界或文件缺失")
        if sha256_file(path) != file["sha256"]:
            raise ValueError(f"快照文件哈希不匹配: {file['path']}")


def open_verified_chunk_table(
    path: Path, entry: dict[str, Any], suffix: str = ""
) -> AbstractContextManager[BinaryIO]:
    """从清单唯一声明打开分块表，随后核对实际读取文件的摘要。"""
    name = f"chunks/{entry['chunk']['key']}{suffix}.parquet"
    matches = [file for file in entry["files"] if file["path"] == name]
    if len(matches) != 1:
        raise ValueError(f"快照清单没有唯一分块表声明: {name}")
    return open_verified_dataset_file(path, name, matches[0]["sha256"])


@stage("chunk_write")
def _write_chunk(
    root: Path, request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> dict[str, Any]:
    """在完成语义校验后提交原始结果和 Parquet，再返回块记录。"""
    frame = normalize_chunk(request, chunk, payload)
    raw_path = root / "chunks" / f"{chunk.key}.json.gz"
    table_path = raw_path.with_suffix("").with_suffix(".parquet")
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, allow_nan=False
    ).encode()
    raw_path.write_bytes(gzip.compress(serialized, mtime=0))
    frame.to_parquet(table_path, index=False, compression="zstd")
    extra_files = []
    if isinstance(request.query, SecFinancialQuery):
        from qrs.data.sources.us.sec.sec import materialize_tables

        extra_files = materialize_tables(root, request, chunk, payload)
    return {
        "chunk": chunk.model_dump(mode="json"),
        "rows": len(frame),
        "retrieved_at": payload["retrieved_at"],
        "capture_level": payload["capture_level"],
        "warnings": payload["warnings"],
        "files": [
            {"path": str(path.relative_to(root)), "sha256": sha256_file(path)}
            for path in (raw_path, table_path)
        ]
        + extra_files,
    }


def _reuse_ticker_detail_chunks(
    settings: Settings,
    request: IngestRequest,
    revision: str,
    destination: Path,
    chunks: list[RequestChunk],
) -> dict[str, Any]:
    """核验旧任务原始响应，并用当前转换代码重建已完成详情块。"""
    old_staging, old_published = _paths(settings, request, revision)
    source = old_published if old_published.exists() else old_staging
    state_path = source / (
        "manifest.json" if source == old_published else "progress.json"
    )
    state = read_json(state_path)
    if state["request_hash"] != ingestion_request_hash(request.model_dump(mode="json")):
        raise ValueError("复用历史详情要求完全相同的冻结请求")
    expected = [chunk.model_dump(mode="json") for chunk in chunks]
    if source == old_staging and state.get("planned_chunks") != expected:
        raise ValueError("复用历史详情的分块计划已经改变")
    entries = state.get("entries", list(state.get("completed", {}).values()))
    known = {chunk.key: chunk for chunk in chunks}
    completed: dict[str, Any] = {}
    for entry in entries:
        chunk = RequestChunk.model_validate(entry["chunk"])
        if chunk.key not in known or chunk != known[chunk.key]:
            raise ValueError("复用历史详情包含请求范围外的分块")
        _verify_files(source, entry)
        raw_path = source / "chunks" / f"{chunk.key}.json.gz"
        payload = json.loads(gzip.decompress(raw_path.read_bytes()))
        completed[chunk.key] = _write_chunk(destination, request, chunk, payload)
    return completed


def _reuse_sec_industry_chunks(
    settings: Settings,
    request: IngestRequest,
    reference: str,
    destination: Path,
    chunks: list[RequestChunk],
) -> dict[str, Any]:
    """从旧行业快照复用完整 SUB 原文，并按新发行人清单重新解析。"""
    if not isinstance(request.query, SecIndustryQuery):
        raise TypeError("SEC行业复用只接受SecIndustryQuery")
    if "@" in reference:
        dataset_id, revision = reference.split("@", 1)
    else:
        dataset_id, revision = request.dataset_id, reference
    source = (
        settings.data_sources_root
        / "sec"
        / "datasets"
        / dataset_id
        / "revisions"
        / revision
    )
    if not source.is_dir():
        raise FileNotFoundError(f"SEC行业复用版本不存在: {source}")
    state, _ = _validated_snapshot(source)
    old_request = IngestRequest.model_validate(state["request"])
    if not isinstance(old_request.query, SecIndustryQuery):
        raise ValueError("SEC行业只能复用另一份SEC行业快照")
    old_query = old_request.query
    query = request.query
    if (
        old_query.start != query.start
        or old_query.end_exclusive > query.end_exclusive
        or old_query.classification != query.classification
        or old_query.availability_policy != query.availability_policy
    ):
        raise ValueError("SEC行业复用要求起点和分类口径一致，旧范围不得超过新范围")
    expected = {chunk.key: chunk for chunk in chunks}
    entries = state.get("entries", [])
    old_chunks = {chunk.key: chunk for chunk in plan_chunks(old_request)}
    if {str(entry["chunk"]["key"]) for entry in entries} != set(old_chunks):
        raise ValueError("SEC行业复用版本的分块不完整")
    completed: dict[str, Any] = {}
    for entry in entries:
        chunk = RequestChunk.model_validate(entry["chunk"])
        if chunk.key not in expected or chunk != expected[chunk.key]:
            raise ValueError("SEC行业复用版本的归档或分块边界已经改变")
        _verify_files(source, entry)
        raw_path = source / "chunks" / f"{chunk.key}.json.gz"
        payload = json.loads(gzip.decompress(raw_path.read_bytes()))
        record = _write_chunk(destination, request, chunk, payload)
        reused_raw = destination / "chunks" / f"{chunk.key}.json.gz"
        reused_raw.unlink()
        os.link(raw_path, reused_raw)
        for file in record["files"]:
            if file["path"] == str(reused_raw.relative_to(destination)):
                file["sha256"] = sha256_file(raw_path)
        completed[chunk.key] = record
    return completed


class RetryableAcquisition(TimeoutError):
    """完整记录了一批临时网络故障，允许调度续采同一份暂存。"""

    def __init__(self, revision: str, count: int):
        """保留原始暂存身份，不从错误文字提取路径。"""
        self.revision = revision
        super().__init__(
            f"revision={revision} 的 {count} 个来源块暂时不可用，已保留进度"
        )


def ingest_dataset(
    settings: Settings,
    request: IngestRequest,
    *,
    resume: str | None = None,
    max_chunks: int | None = None,
    reuse_downloads: str | None = None,
) -> dict[str, Any]:
    """迁移后的工作区逐次登记手工执行，保留原获取返回值和失败语义。"""
    from uuid import uuid4

    from qrs.data.quality.error_classifier import classify_data_error

    from .ops_store import DataOpsStore

    store = DataOpsStore(settings)
    run_id = "manual-" + uuid4().hex
    from qrs.data.assets.feed_index import classify_dataset

    feed_id, _ = classify_dataset(
        {
            "source_id": request.source_id,
            "dataset_id": request.dataset_id,
            "request": request.model_dump(mode="json"),
        }
    )
    store.record_run_start(
        run_id,
        request.source_id + ":" + request.dataset_id,
        pipeline_id=None,
        source_id=request.source_id,
        trigger="manual",
        target_date=None,
        metadata={
            "request_hash": ingestion_request_hash(request.model_dump(mode="json")),
            "resume": resume,
            "max_chunks": max_chunks,
            "feed_id": feed_id,
        },
    )
    try:
        from qrs.data.assets.access import acquisition_scope, check_current_acquisition
        from qrs.data.assets.reference_access import (
            check_dataset_access,
            native_access_key,
        )

        key = native_access_key(request.source_id, request.dataset_id)
        _, published = _paths(settings, request, resume or "unused")
        if resume and published.exists():
            check_dataset_access(
                settings, request.source_id, request.dataset_id, resume
            )
            result = _ingest_dataset_impl(
                settings,
                request,
                resume=resume,
                max_chunks=max_chunks,
                reuse_downloads=reuse_downloads,
            )
        else:
            selected = getattr(request.query, "symbols", None)
            with ExitStack() as stack:
                for identity in dict.fromkeys([key, *([feed_id] if feed_id else [])]):
                    stack.enter_context(
                        acquisition_scope(
                            settings,
                            identity,
                            selected or [],
                            all_symbols=selected is None,
                        )
                    )
                for parent_revision in (request.parent_revision, reuse_downloads):
                    if parent_revision:
                        prior_staging, prior_published = _paths(
                            settings, request, parent_revision
                        )
                        if (
                            parent_revision == reuse_downloads
                            and not prior_published.exists()
                        ):
                            from qrs.data.assets.access import (
                                authorization_scope,
                                check_feed_access,
                            )

                            progress = read_json(prior_staging / "progress.json")
                            if progress.get(
                                "authorization_scope"
                            ) != authorization_scope(settings, key):
                                raise PermissionError("重解析暂存缺少同范围归属证据")
                            for operation in ("read", "derive"):
                                check_feed_access(
                                    settings,
                                    key,
                                    operation,
                                    manifest={
                                        "authorization_scope": progress[
                                            "authorization_scope"
                                        ]
                                    },
                                )
                        else:
                            check_dataset_access(
                                settings,
                                request.source_id,
                                request.dataset_id,
                                parent_revision,
                                "derive",
                            )
                result = _ingest_dataset_impl(
                    settings,
                    request,
                    resume=resume,
                    max_chunks=max_chunks,
                    reuse_downloads=reuse_downloads,
                )
                check_current_acquisition()
    except Exception as error:
        message = safe_error(error, credentials(settings))
        failure = classify_data_error(
            error if getattr(error, "transport_diagnostic", False) else message
        )
        evidence = settings.storage_root / "data_ops/runs" / run_id / "failure.json"
        write_json(evidence, {"message": message, "error_type": type(error).__name__})
        store.record_run_failure(
            run_id,
            failure.code,
            failure.summary,
            evidence_path=str(evidence.relative_to(settings.storage_root)),
            next_retry_at=None,
        )
        raise
    if result["status"] == AcquisitionStatus.PUBLISHED:
        store.record_run_success(run_id, result["revision"])
    else:
        store.record_run_failure(
            run_id,
            "ACQUISITION_INCOMPLETE",
            "本次获取已保存进度，数据尚未完整发布，可显式接续",
            evidence_path=str(
                (Path(result["path"]) / "progress.json").relative_to(
                    settings.storage_root
                )
            ),
            next_retry_at=None,
        )
    return result


def _ingest_dataset_impl(
    settings: Settings,
    request: IngestRequest,
    *,
    resume: str | None = None,
    max_chunks: int | None = None,
    reuse_downloads: str | None = None,
) -> dict[str, Any]:
    """按冻结配方获取或恢复，全部完成才发布；主动分段返回 incomplete。"""
    if max_chunks is not None and max_chunks < 1:
        raise ValueError("max_chunks 必须为正整数")
    if reuse_downloads is not None and (
        resume is not None
        or not isinstance(
            request.query,
            (SecFinancialQuery, SecIndustryQuery, MassiveTickerDetailsQuery),
        )
    ):
        raise ValueError("reuse-downloads 只用于支持重解析且请求相同的来源")
    revision = (
        resume or f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{random_secrets.token_hex(3)}"
    )
    staging, destination = _paths(settings, request, revision)
    request_dict = request.model_dump(mode="json")
    request_hash = ingestion_request_hash(request_dict)
    from qrs.data.assets.access import authorization_scope
    from qrs.data.assets.reference_access import native_access_key

    native_key = native_access_key(request.source_id, request.dataset_id)
    scope = authorization_scope(settings, native_key)

    if isinstance(request.query, AlpacaWindowBarsQuery):
        from qrs.data.sources.us.alpaca.windows import (
            validate_minute_acquisition,
        )

        validate_minute_acquisition(settings, request.query)
    lock = staging.parent / f"{revision}.lock"
    with exclusive_lock(lock):
        if destination.exists():
            manifest = read_json(destination / "manifest.json")
            if manifest["request_hash"] != request_hash:
                raise ValueError("已发布 revision 与请求不一致")
            return {
                "status": AcquisitionStatus.PUBLISHED,
                "revision": revision,
                "path": str(destination),
                "manifest": manifest,
            }
        parent = None
        if request.parent_revision is not None and isinstance(
            request.query, SecFinancialQuery
        ):
            from qrs.data.sources.us.sec.sec_updates import validate_parent

            _, parent = _paths(settings, request, request.parent_revision)
            validate_parent(parent, request)
        if request.parent_revision is not None and isinstance(
            request.query, FredHistoryQuery
        ):
            from qrs.data.sources.us.fred.fred import load_history

            _, parent = _paths(settings, request, request.parent_revision)
            _, parent_manifest = load_history(parent)
            previous = IngestRequest.model_validate(parent_manifest["request"])
            previous_query = previous.query
            query = request.query
            if not isinstance(query, FredHistoryQuery) or not isinstance(
                previous_query, FredHistoryQuery
            ):
                raise ValueError("父版本必须是 FRED 历史研究表")
            fixed = {
                "start",
                "series_ids",
                "realtime_start",
                "definition_version",
                "units",
                "output_type",
                "availability_policy",
            }
            if any(
                getattr(query, key) != getattr(previous_query, key) for key in fixed
            ):
                raise ValueError("更新改变了数据定义或历史覆盖起点")
            if (
                query.end_exclusive < previous_query.end_exclusive
                or query.realtime_end < previous_query.realtime_end
            ):
                raise ValueError("更新必须覆盖完整父版本观察区和实时区")
            if query.incremental_start is not None:
                if query.incremental_start > previous_query.realtime_end:
                    raise ValueError("增量窗口必须与父版本截止日重叠")
                last_full = date.fromisoformat(
                    parent_manifest.get(
                        "last_full_reconciliation", str(previous_query.realtime_end)
                    )
                )
                if (query.realtime_end - last_full).days >= 30:
                    raise ValueError("距上次全量核对已满 30 天，请执行全量更新")
        pipeline = _pipeline_identity(
            request.source_id,
            official_fred=isinstance(request.query, FredHistoryQuery),
            official_sec=isinstance(
                request.query, (SecFinancialQuery, SecIndustryQuery)
            ),
            alpaca_window=isinstance(request.query, AlpacaWindowBarsQuery),
        )
        chunks = plan_chunks(request)
        if resume:
            state = read_json(staging / "progress.json")
            if state.get("authorization_scope") != scope:
                raise PermissionError("原生暂存范围不符或缺少归属，禁止跨范围续采")
            if state["request_hash"] != request_hash or state["pipeline"] != pipeline:
                raise ValueError(
                    "恢复请求或获取代码、依赖已改变，请使用原版本恢复或新建快照"
                )
            if state["planned_chunks"] != [
                chunk.model_dump(mode="json") for chunk in chunks
            ]:
                raise ValueError("恢复任务分块计划不一致")
        else:
            staging.mkdir(parents=True, exist_ok=False)
            state = {
                "authorization_scope": scope,
                "schema_version": SNAPSHOT_SCHEMA,
                "source_id": request.source_id,
                "dataset_id": request.dataset_id,
                "revision": revision,
                "created_at": datetime.now(UTC).isoformat(),
                "request": request_dict,
                "request_hash": request_hash,
                "pipeline": pipeline,
                "planned_chunks": [chunk.model_dump(mode="json") for chunk in chunks],
                "completed": {},
            }
            with stage("progress_write"):
                write_json(staging / "progress.json", state)
            if reuse_downloads is not None:
                state["reused_download_revision"] = reuse_downloads
                if isinstance(request.query, SecFinancialQuery):
                    from qrs.data.sources.us.sec.sec_transport import clone_downloads

                    state["reused_file_count"] = clone_downloads(
                        settings, request, reuse_downloads, staging
                    )
                elif isinstance(request.query, SecIndustryQuery):
                    state["completed"] = _reuse_sec_industry_chunks(
                        settings, request, reuse_downloads, staging, chunks
                    )
                    state["reused_chunk_count"] = len(state["completed"])
                else:
                    state["completed"] = _reuse_ticker_detail_chunks(
                        settings, request, reuse_downloads, staging, chunks
                    )
                    state["reused_chunk_count"] = len(state["completed"])
                with stage("progress_write"):
                    write_json(staging / "progress.json", state)
        known = {item.key: item for item in chunks}
        for key, entry in state["completed"].items():
            if key not in known or entry["chunk"] != known[key].model_dump(mode="json"):
                raise ValueError("暂存完成记录不属于冻结分块计划")
            _verify_files(staging, entry)
        secret_values = credentials(settings)
        processed = 0
        reused = len(state["completed"])
        try:
            if isinstance(request.query, (AlpacaBarsQuery, AlpacaWindowBarsQuery)):
                pending = [
                    chunk for chunk in chunks if chunk.key not in state["completed"]
                ]
                if max_chunks is not None:
                    pending = pending[:max_chunks]
                with ThreadPoolExecutor(
                    max_workers=min(ALPACA_BATCH_FETCH_WORKERS, len(pending) or 1)
                ) as executor:
                    daily = (
                        isinstance(request.query, AlpacaBarsQuery)
                        and request.query.interval == "1d"
                    )
                    groups = (
                        [pending[i : i + 50] for i in range(0, len(pending), 50)]
                        if daily
                        else [[row] for row in pending]
                    )
                    futures = {
                        executor.submit(
                            copy_context().run,
                            fetch_alpaca_daily_batch if daily else fetch_chunk,
                            settings,
                            request,
                            group if daily else group[0],
                            secret_values,
                        ): group
                        for group in groups
                    }
                    for future in as_completed(futures):
                        group = futures[future]
                        try:
                            payload = future.result()
                        except RuntimeError as exc:
                            message = safe_error(exc, secret_values)
                            at = datetime.now(UTC).isoformat()
                            for chunk in group:
                                state.setdefault("failed_chunks", {})[chunk.key] = {
                                    "subject": chunk.subject,
                                    "error": message,
                                    "at": at,
                                    "retryable": daily
                                    and isinstance(exc, AlpacaUnavailable),
                                }
                            with stage("progress_write"):
                                write_json(staging / "progress.json", state)
                            write_json(
                                staging / "failure.json",
                                dict(
                                    at=at,
                                    error=message,
                                    revision=revision,
                                    completed_chunks=len(state["completed"]),
                                ),
                            )
                            logging.getLogger(__name__).error(
                                "Alpaca 行情批次 %s 失败，继续其他块: %s",
                                [item.subject for item in group],
                                message,
                            )
                            processed += len(group)
                            continue
                        encoded = json.dumps(
                            payload, ensure_ascii=False, allow_nan=False
                        )
                        for value in secret_values.values():
                            encoded = encoded.replace(value, "[redacted]")
                        data = json.loads(encoded)
                        for chunk in group:
                            entry = _write_chunk(staging, request, chunk, data)
                            state["completed"][chunk.key] = entry
                            state.get("failed_chunks", {}).pop(chunk.key, None)
                            processed += 1
                        # 逐证券核验原件，整批写完才提交进度。未提交的批次重新获取。
                        with stage("progress_write"):
                            write_json(staging / "progress.json", state)
                        logging.getLogger(__name__).info(
                            "revision=%s 完成=%s/%s 标的=%s 页数=%s",
                            revision,
                            len(state["completed"]),
                            len(chunks),
                            [item.subject for item in group],
                            len(data.get("pages", [])),
                        )
            for chunk in chunks:
                if chunk.key in state["completed"]:
                    continue
                if isinstance(request.query, (AlpacaBarsQuery, AlpacaWindowBarsQuery)):
                    continue
                if max_chunks is not None and processed >= max_chunks:
                    break
                if isinstance(
                    request.query, (SecFinancialQuery, MassiveTickerDetailsQuery)
                ):
                    try:
                        payload = fetch_chunk(
                            settings,
                            request,
                            chunk,
                            secret_values,
                            staging
                            if isinstance(request.query, SecFinancialQuery)
                            else None,
                        )
                        encoded = json.dumps(
                            payload, ensure_ascii=False, allow_nan=False
                        )
                        entry = _write_chunk(
                            staging, request, chunk, json.loads(encoded)
                        )
                    except Exception as exc:
                        message = safe_error(exc, secret_values)
                        state.setdefault("failed_chunks", {})[chunk.key] = {
                            "subject": chunk.subject,
                            "error": message,
                            "at": datetime.now(UTC).isoformat(),
                        }
                        with stage("progress_write"):
                            write_json(staging / "progress.json", state)
                        write_json(
                            staging / "failure.json",
                            {
                                "at": datetime.now(UTC).isoformat(),
                                "error": message,
                                "revision": revision,
                                "completed_chunks": len(state["completed"]),
                            },
                        )
                        logging.getLogger(__name__).error(
                            "独立来源块 %s 失败，保留暂存并继续后续主体: %s",
                            chunk.subject,
                            message,
                        )
                        processed += 1
                        continue
                else:
                    payload = fetch_chunk(settings, request, chunk, secret_values)
                    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                    for value in secret_values.values():
                        encoded = encoded.replace(value, "[redacted]")
                    entry = _write_chunk(staging, request, chunk, json.loads(encoded))
                state["completed"][chunk.key] = entry
                state.get("failed_chunks", {}).pop(chunk.key, None)
                with stage("progress_write"):
                    write_json(staging / "progress.json", state)
                processed += 1
                logging.getLogger(__name__).info(
                    "revision=%s 完成=%s/%s 标的=%s 范围=[%s,%s) 行数=%s 页数=%s",
                    revision,
                    len(state["completed"]),
                    len(chunks),
                    chunk.subject,
                    chunk.start,
                    chunk.end_exclusive,
                    entry["rows"],
                    len(payload.get("pages", [])),
                )
        except Exception as exc:
            message = safe_error(exc, secret_values)
            write_json(
                staging / "failure.json",
                {
                    "at": datetime.now(UTC).isoformat(),
                    "error": message,
                    "revision": revision,
                    "completed_chunks": len(state["completed"]),
                },
            )
            raise RuntimeError(
                f"获取失败，revision={revision} 可显式恢复；{message}"
            ) from None
        finally:
            record_chunks(len(chunks), len(state["completed"]), reused)
        if len(state["completed"]) != len(chunks):
            if state.get("failed_chunks"):
                failures = state["failed_chunks"]
                if set(failures) == set(known) - set(state["completed"]) and all(
                    item.get("retryable") is True for item in failures.values()
                ):
                    raise RetryableAcquisition(revision, len(failures))
                raise RuntimeError(
                    f"{len(state['failed_chunks'])} 个独立来源块失败，"
                    "全部文件保留暂存；"
                    f"revision={revision}，必须解决后显式恢复"
                )
            return {
                "status": AcquisitionStatus.INCOMPLETE,
                "path": str(staging),
                "revision": revision,
                "completed_chunks": len(state["completed"]),
                "total_chunks": len(chunks),
            }
        entries = [state["completed"][chunk.key] for chunk in chunks]
        manifest = {
            key: value
            for key, value in state.items()
            if key not in ("completed", "planned_chunks")
        }
        manifest.update(
            data_kind="company_filings"
            if request.query.kind == "sec_filings"
            else "equity_bars"
            if request.query.kind == "massive_bars"
            else PROVIDER_CAPABILITIES[request.source_id]["data_kind"],
            research_ready=False,
            availability_policy="retrieved_at",
            entries=entries,
            row_count=sum(entry["rows"] for entry in entries),
            chunk_count=len(chunks),
            completed_at=datetime.now(UTC).isoformat(),
        )
        if isinstance(request.query, FredHistoryQuery):
            from qrs.data.sources.us.fred.fred import compare_histories

            manifest.update(
                research_ready=True,
                availability_policy=request.query.availability_policy,
                definition_version=request.query.definition_version,
                historical_vintages=True,
                metadata_policy="frozen_historical_semantics",
                update_policy=request.query.update_policy,
                parent_revision=request.parent_revision,
                update_mode="incremental_vintage_reconciliation"
                if request.query.incremental_start is not None
                else "full_history_reconciliation"
                if request.parent_revision is not None
                else "initial_history",
                last_full_reconciliation=str(request.query.realtime_end)
                if request.query.incremental_start is None
                else parent_manifest.get(
                    "last_full_reconciliation",
                    parent_manifest["request"]["query"]["realtime_end"],
                ),
            )
            if parent is not None:
                tables = [
                    pd.read_parquet(staging / "chunks" / f"{chunk.key}.parquet")
                    for chunk in chunks
                ]
                manifest["update_comparison"] = compare_histories(
                    parent,
                    pd.concat(tables, ignore_index=True),
                    request.query.realtime_end,
                )
                manifest["parent_manifest_sha256"] = sha256_file(
                    parent / "manifest.json"
                )
        if isinstance(request.query, SecFinancialQuery):
            manifest.update(
                data_kind="financial_facts",
                availability_policy=request.query.availability_policy,
                mapping_version=request.query.mapping_version,
                historical_vintages=True,
                parent_revision=request.parent_revision,
                update_mode="initial_financial_archive",
            )
            if parent is not None:
                from qrs.data.sources.us.sec.sec_updates import compare_parent

                manifest["update_comparison"] = compare_parent(
                    staging, request, entries
                )
                manifest["parent_manifest_sha256"] = sha256_file(
                    parent / "manifest.json"
                )
                manifest["update_mode"] = (
                    "filing_discovery_with_full_facts_reconciliation"
                )
        if isinstance(request.query, SecIndustryQuery):
            manifest.update(
                data_kind="industry_classification",
                classification="SEC-SIC",
                availability_policy=request.query.availability_policy,
                historical_vintages=True,
            )
        if isinstance(request.query, MassiveSecurityMasterQuery):
            manifest.update(
                data_kind="security_master",
                membership_mode="point_in_time_daily_reference",
                historical_vintages=True,
            )
        if isinstance(request.query, MassiveTickerDetailsQuery):
            manifest.update(
                data_kind="historical_ticker_details",
                availability_policy="retrieved_at_unverified_historical_fields",
                historical_vintages=False,
            )
        if isinstance(request.query, MassiveNewsQuery):
            manifest.update(
                data_kind="equity_news_events",
                availability_policy="provider_published_utc",
                historical_vintages=False,
            )
        from qrs.data.assets.access import check_current_acquisition

        check_current_acquisition()
        if authorization_scope(settings, native_key) != scope:
            raise PermissionError("原生发布期间授权范围变化，禁止提交")
        manifest["authorization_scope"] = scope
        DataKind(manifest["data_kind"])
        write_json(staging / "manifest.json", manifest)
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(destination)
        return {
            "status": AcquisitionStatus.PUBLISHED,
            "revision": revision,
            "path": str(destination),
            "manifest": manifest,
        }


def ingestion_status(
    settings: Settings, request: IngestRequest, revision: str
) -> dict[str, Any]:
    """读取暂存进度或正式发布状态，不接触凭据和上游接口。"""
    staging, destination = _paths(settings, request, revision)
    return acquisition_status(
        destination if destination.exists() else staging,
        expected_request_hash=ingestion_request_hash(request.model_dump(mode="json")),
    )


def audit_snapshot(path: Path) -> dict[str, Any]:
    """重读每块来源结果并重算表，检查身份、范围、哈希和转换一致性。"""
    manifest = read_json(path / "manifest.json")
    errors: list[str] = []
    if manifest.get("schema_version") != SNAPSHOT_SCHEMA:
        raise ValueError("不是受支持的来源快照 Schema")
    request = IngestRequest.model_validate(manifest["request"])
    if isinstance(request.query, AlpacaWindowBarsQuery):
        try:
            from qrs.data.sources.us.alpaca.windows import (
                validate_minute_acquisition_parent,
            )

            parent = (
                path.parents[4]
                / "derived"
                / "datasets"
                / request.query.discovery_dataset_id
                / "revisions"
                / request.query.discovery_revision
            )
            validate_minute_acquisition_parent(parent, request.query)
        except Exception as exc:
            errors.append(f"候选父版本核对失败: {type(exc).__name__}: {exc}")
    chunks = plan_chunks(request)
    if (
        manifest["source_id"] != request.source_id
        or manifest["dataset_id"] != request.dataset_id
    ):
        errors.append("manifest 身份与请求不一致")
    if (
        path.name != manifest["revision"]
        or path.parent.parent.name != manifest["dataset_id"]
        or path.parents[3].name != manifest["source_id"]
    ):
        errors.append("manifest 身份与物理路径不一致")
    if ingestion_request_hash(manifest["request"]) != manifest["request_hash"]:
        errors.append("请求摘要不匹配")
    entries = manifest["entries"]
    if [item["chunk"] for item in entries] != [
        item.model_dump(mode="json") for item in chunks
    ]:
        errors.append("manifest 分块计划不完整或顺序不一致")
    rows = 0
    empty_chunks = []
    symbol_coverage = []
    sec_coverage = []
    for entry in entries:
        try:
            chunk = RequestChunk.model_validate(entry["chunk"])
            _verify_files(path, entry)
            raw_path = path / "chunks" / f"{chunk.key}.json.gz"
            table_path = path / "chunks" / f"{chunk.key}.parquet"
            if not isinstance(request.query, SecFinancialQuery) and {
                item["path"] for item in entry["files"]
            } != {
                str(raw_path.relative_to(path)),
                str(table_path.relative_to(path)),
            }:
                raise ValueError("分块文件清单不匹配")
            payload = json.loads(gzip.decompress(raw_path.read_bytes()))
            if (
                isinstance(request.query, FredHistoryQuery)
                and request.query.incremental_start is not None
            ):
                from qrs.data.sources.us.fred.fred_updates import parent_state

                if payload.get("inherited") != parent_state(
                    path.parent / str(request.parent_revision), request, chunk
                ):
                    raise ValueError("FRED 增量父事实与已审计父表不一致")
            expected = normalize_chunk(request, chunk, payload)
            actual = pd.read_parquet(table_path)
            pd.testing.assert_frame_equal(expected, actual)
            if isinstance(request.query, SecFinancialQuery):
                from qrs.data.sources.us.sec.sec import audit_tables

                sec_coverage.append(
                    audit_tables(path, request, chunk, payload, entry["files"])
                )
            if len(actual) != entry["rows"]:
                raise ValueError("块记录行数不一致")
            rows += len(actual)
            if actual.empty:
                empty_chunks.append(chunk.key)
            if isinstance(request.query, OpenBBEquityQuery):
                from qrs.data.sources.multi.openbb.openbb_daily import (
                    audit_daily_coverage,
                )

                coverage = audit_daily_coverage(
                    actual,
                    chunk.subject,
                    str(chunk.start),
                    str(chunk.end_exclusive),
                    manifest["dataset_id"],
                    manifest["revision"],
                    request.query.coverage_policy,
                )
                symbol_coverage.append(coverage)
        except Exception as exc:
            errors.append(f"块 {entry['chunk']['key']}: {type(exc).__name__}: {exc}")
    if rows != manifest["row_count"] or len(chunks) != manifest["chunk_count"]:
        errors.append("manifest 汇总行数或块数不一致")
    if manifest.get("update_mode") == "overlap_reconciliation":
        try:
            from qrs.data.sources.us.massive.massive_update import audit_update_manifest

            if request.source_id != "massive":
                raise ValueError("重叠合并模式只接受 Massive 来源")
            audit_update_manifest(manifest)
        except Exception as exc:
            errors.append(f"增量差异核对失败: {exc}")
    if not rows:
        errors.append("整个快照没有数据")
    report = {
        "source_id": manifest["source_id"],
        "dataset_id": manifest["dataset_id"],
        "revision": manifest["revision"],
        "manifest_sha256": sha256_file(path / "manifest.json"),
        "status": AuditStatus.FAILED if errors else AuditStatus.PASSED,
        "scope": "provider_snapshot_integrity",
        "research_ready": False,
        "availability_verified": False,
        "rows": rows,
        "empty_chunks": empty_chunks,
        "errors": errors,
        "limitations": [
            "尚未完成研究身份映射与可用时间审计",
            "未证明历史来源覆盖和修订完整性",
        ],
    }
    if isinstance(request.query, FredHistoryQuery):
        if (
            manifest.get("availability_policy") != request.query.availability_policy
            or manifest.get("definition_version") != request.query.definition_version
            or manifest.get("historical_vintages") is not True
            or manifest.get("research_ready") is not True
        ):
            errors.append("FRED 研究声明与冻结合同不一致")
        if request.parent_revision is not None:
            try:
                from qrs.data.sources.us.fred.fred import compare_histories

                parent = path.parent / request.parent_revision
                parent_manifest = read_json(parent / "manifest.json")
                if "last_full_reconciliation" in manifest:
                    expected_full = (
                        parent_manifest.get(
                            "last_full_reconciliation",
                            parent_manifest["request"]["query"]["realtime_end"],
                        )
                        if request.query.incremental_start is not None
                        else str(request.query.realtime_end)
                    )
                    expected_mode = (
                        "incremental_vintage_reconciliation"
                        if request.query.incremental_start is not None
                        else "full_history_reconciliation"
                    )
                    if (
                        manifest["last_full_reconciliation"] != expected_full
                        or manifest.get("update_mode") != expected_mode
                    ):
                        raise ValueError("FRED 更新模式或全量核对日期不能复算")
                if (
                    sha256_file(parent / "manifest.json")
                    != manifest["parent_manifest_sha256"]
                ):
                    raise ValueError("父版本 manifest 哈希改变")
                tables = [
                    pd.read_parquet(path / "chunks" / f"{chunk.key}.parquet")
                    for chunk in chunks
                ]
                if (
                    compare_histories(
                        parent,
                        pd.concat(tables, ignore_index=True),
                        request.query.realtime_end,
                    )
                    != manifest["update_comparison"]
                ):
                    raise ValueError("FRED 更新对比不能复算")
            except Exception as exc:
                errors.append(f"父版本核对失败: {exc}")
        report.update(
            status="failed" if errors else "passed",
            scope="fred_date_precision_research",
            research_ready=not errors,
            availability_verified=not errors,
            research_availability_policy=request.query.availability_policy,
            time_precision="date",
            limitations=[
                "FRED 版本日期按美国中部次日零点可用，不支持盘中发布事件研究",
                "可知性仅证明 FRED 归档记录，原始机构实际发布时间未核验",
                "完整核对仅覆盖冻结观察区，区间外的历史修订不在保证范围",
            ],
        )
    if isinstance(request.query, SecFinancialQuery):
        if request.parent_revision is not None:
            try:
                from qrs.data.sources.us.sec.sec_updates import compare_parent

                parent = path.parent / request.parent_revision
                if (
                    sha256_file(parent / "manifest.json")
                    != manifest["parent_manifest_sha256"]
                    or compare_parent(path, request, entries)
                    != manifest["update_comparison"]
                ):
                    raise ValueError("SEC 父版本摘要或事实差异不能复算")
            except Exception as exc:
                errors.append(f"SEC 父版本核对失败: {exc}")
        complete = not errors and all(
            not item["unmatched_core_fact_ids"] and not item["conflicting_metric_ids"]
            for item in sec_coverage
        )
        report.update(
            status="failed" if errors else "passed",
            scope="sec_financial_research",
            research_ready=complete,
            availability_verified=complete,
            research_availability_policy=request.query.availability_policy,
            time_precision="second",
            issuer_coverage=sec_coverage,
            unmapped_symbols=request.query.unmapped_symbols,
            limitations=[
                "现存股票池及当前发行人关系含幸存者偏差，历史代码变更未核验",
                "公开时间采用接受时间加一小时的冻结保守假设，实际传播时间未逐笔核实",
                "首批清洗指标只开放美国会计准则的标准公司层面美元事实",
                "外国发行人表单、分部指标、累计额推导及 TTM 尚未开放研究读取",
                "8-K 与 EX-99 原文标记为初步结果，尚未纳入标准指标",
            ],
        )
    if isinstance(request.query, SecIndustryQuery):
        from qrs.data.sources.us.sec.sec_industry import audit_industry

        try:
            coverage = audit_industry(path, request)
        except Exception as exc:
            errors.append(f"SEC行业覆盖审计失败: {exc}")
            coverage = []
        report.update(
            status="failed" if errors else "passed",
            scope="sec_industry_date_research",
            research_ready=not errors,
            availability_verified=False,
            research_availability_policy=request.query.availability_policy,
            time_precision="date",
            industry_coverage=coverage,
            limitations=[
                "SIC按原申报日期重建，官方归档可能事后修订，未取得不可修订历史发布档案",
                "可用时间采用申报日后纽约零点假设；接受时间原字符串保持原样",
                "当前证券与发行人关系含幸存者偏差；缺失行业必须由消费端明确失败",
                "保存完整SUB原文，ZIP的其他成员不属于本请求范围；SIC不是GICS",
            ],
        )
    if isinstance(request.query, OpenBBEquityQuery):
        report.update(
            scope="daily_equity_research",
            research_ready=not errors,
            research_availability_policy="session_close",
            price_adjustment="total_return",
            symbol_coverage=symbol_coverage,
            coverage_policy=request.query.coverage_policy,
            limitations=[
                "历史可用时间采用收盘假设，未验证历史发布延迟",
                "当前获取的复权历史含后续公司行动信息，非历史修订版本",
                "仅支持现存美股样本与静态证券映射，含幸存者偏差",
                "Yahoo 原价字段已按拆股调整；回测为复权单位模拟",
                "每股首末日期以覆盖清单为准，实验不得请求未保存的交易日",
            ],
        )
    write_json(path / "quality_report.json", report)
    return report


def _validated_snapshot(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """读取与来源快照身份绑定的审计报告，不重复全量文件审计。"""
    manifest = read_json(path / "manifest.json")
    report = read_json(path / "quality_report.json")
    if manifest.get("schema_version") != SNAPSHOT_SCHEMA:
        raise ValueError("当前读取入口只接受来源快照")
    if any(
        report.get(key) != manifest[key]
        for key in ("source_id", "dataset_id", "revision")
    ):
        raise ValueError("质量报告与来源快照身份不一致")
    if report["status"] != "passed" or report["manifest_sha256"] != sha256_file(
        path / "manifest.json"
    ):
        raise ValueError("来源快照未通过审计或报告与 manifest 不匹配")
    return manifest, report


def iter_snapshot_frames(path: Path, batch_size: int = 10000) -> Iterator[pd.DataFrame]:
    """分批读取已审计来源表并附加血缘，供检查与后续研究标准化复用。"""
    if batch_size < 1:
        raise ValueError("batch_size 必须为正整数")
    manifest, _ = _validated_snapshot(path)
    for entry in manifest["entries"]:
        file = pq.ParquetFile(path / "chunks" / f"{entry['chunk']['key']}.parquet")
        for batch in file.iter_batches(batch_size=batch_size):
            frame = batch.to_pandas()
            for key in ("source_id", "dataset_id", "revision"):
                frame[key] = manifest[key]
            yield frame


def inspect_snapshot(path: Path, limit: int = 10) -> dict[str, Any]:
    """读取已审计快照的有限样本，明确只展示来源级数据。"""
    if not 1 <= limit <= 1000:
        raise ValueError("limit 必须位于 1 到 1000")
    manifest, report = _validated_snapshot(path)
    parts = []
    count = 0
    for entry in manifest["entries"]:
        with open_verified_chunk_table(path, entry) as file:
            batch = next(
                pq.ParquetFile(file).iter_batches(batch_size=limit - count), None
            )
            if batch is None:
                continue
            frame = batch.to_pandas()
        for key in ("source_id", "dataset_id", "revision"):
            frame[key] = manifest[key]
        parts.append(frame)
        count += len(frame)
        if count >= limit:
            break
    frame = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    return {
        "source_id": manifest["source_id"],
        "dataset_id": manifest["dataset_id"],
        "revision": manifest["revision"],
        "data_kind": manifest["data_kind"],
        "row_count": manifest["row_count"],
        "research_ready": report["research_ready"],
        "sample": json.loads(frame.to_json(orient="records", date_format="iso")),
        "quality": report,
    }
