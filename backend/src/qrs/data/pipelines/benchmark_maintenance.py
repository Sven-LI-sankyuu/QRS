"""独立维护五项核心比较基准的每日收盘版本。

纽约自然日 00:20 后处理前一完整自然日；沿用现有基准库的增量更新、审计和
DataIndex 登记。每轮先只读核验现有版本，已完整覆盖时不请求供应商。
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from datetime import time as daytime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from qrs.config import Settings, get_settings
from qrs.data.assets.contracts import DatasetUpdateRequest
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines.maintenance_status import (
    MaintenancePhase,
)
from qrs.data.quality.audit import audit_file
from qrs.data.sources.benchmark import (
    BenchmarkDefinition,
    BenchmarkUpstreamUnavailable,
    _read_repair_evidence,
    _sessions,
    load_benchmark_catalog,
    validate_update_request_evidence,
)
from qrs.data.sources.registry import get_data_source
from qrs.data.transport.provider_transport import (
    credentials,
    install_shared_proxy,
    safe_error,
)
from qrs.io import read_json, sha256_file

SOURCE = "benchmark_library"
NEW_YORK = ZoneInfo("America/New_York")


def target_date(now: datetime | None = None) -> date:
    """按纽约 00:20 确定刚结束且已等待供应商历史权限的自然日。"""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("当前时刻必须带时区")
    local = moment.astimezone(NEW_YORK)
    days_back = 1 if local.time() >= daytime(0, 20) else 2
    return local.date() - timedelta(days=days_back)


def _validated_revision(
    settings: Settings, path: Path, revision: str, end: date
) -> dict[str, Any]:
    """只读核验目录身份、原始文件摘要和每项原定交易日覆盖。"""
    catalog = load_benchmark_catalog(settings)
    definitions = {
        row.benchmark_id: row.model_dump(mode="json") for row in catalog.benchmarks
    }
    manifest = read_json(path / "manifest.json")
    quality = read_json(path / "quality_report.json")
    if (
        manifest.get("source_id") != SOURCE
        or manifest.get("dataset_id") != catalog.dataset_id
        or manifest.get("revision") != revision
        or manifest.get("upstream_source_id") != "yahoo_finance"
        or manifest.get("symbols") != list(definitions)
        or manifest.get("symbol_count") != len(definitions)
        or manifest.get("request", {}).get("price_field") != catalog.price_field
        or quality.get("dataset_id") != catalog.dataset_id
        or quality.get("revision") != revision
        or quality.get("status") != "passed"
        or quality.get("checked_file_count") != len(definitions)
        or quality.get("symbols_with_issues") != 0
        or quality.get("issues") != []
    ):
        raise ValueError("核心基准版本或已存审计身份不一致")
    validate_update_request_evidence(path, manifest)
    request = manifest["request"]
    actual_end = date.fromisoformat(request["end_exclusive"])
    if actual_end != end:
        raise ValueError("核心基准版本未覆盖目标自然日或包含未来日期")
    entries = manifest.get("files")
    if not isinstance(entries, list) or len(entries) != len(definitions):
        raise ValueError("核心基准文件数量不符合目录")
    if {row.get("benchmark_id") for row in entries} != set(definitions):
        raise ValueError("核心基准文件成员不符合目录")
    last_dates: dict[str, str] = {}
    for row in entries:
        identifier = row["benchmark_id"]
        definition = BenchmarkDefinition.from_manifest(row)
        if definition.model_dump(mode="json") != definitions[identifier]:
            raise ValueError(f"核心基准目录定义改变: {identifier}")
        file = (path / row["file"]).resolve()
        if not file.is_relative_to(path.resolve()):
            raise ValueError(f"核心基准文件路径逃逸: {identifier}")
        _read_repair_evidence(path, row)
        result = audit_file(
            path,
            {**row, "symbol": identifier},
            _sessions(
                row["calendar"],
                request["start_inclusive"],
                request["end_exclusive"],
                row["known_market_closures"],
            ),
            enforce_ohlc=False,
            allowed_trailing_sessions=row["freshness_lag_sessions"],
        )
        last_date = result["last_date"]
        if (
            result["errors"]
            or result["first_date"] != row["first_date"]
            or not isinstance(last_date, str)
            or last_date != row["last_date"]
            or last_date >= end.isoformat()
        ):
            raise ValueError(f"核心基准文件或目标日覆盖失败: {identifier}")
        last_dates[identifier] = last_date
    return {
        "revision": revision,
        "published_at": manifest["created_at"],
        "manifest_sha256": sha256_file(path / "manifest.json"),
        "quality_sha256": sha256_file(path / "quality_report.json"),
        "last_dates": last_dates,
    }


def refresh_benchmarks(
    settings: Settings, target: date, *, registry: DataIndex | None = None
) -> dict[str, Any]:
    """严格检查最新登记版本，缺目标日时追加并审计一个新版本。"""
    catalog = load_benchmark_catalog(settings)
    registry = registry or DataIndex(settings)
    rows = [
        row
        for row in registry.list_datasets()
        if row["source_id"] == SOURCE and row["dataset_id"] == catalog.dataset_id
    ]
    if not rows:
        raise FileNotFoundError("核心基准缺少已登记基础版本，禁止自动全量重建")
    latest = rows[0]
    if latest["status"] != "passed":
        raise ValueError("最新核心基准登记版本未通过审计")
    base = (
        settings.data_sources_root
        / SOURCE
        / "datasets"
        / catalog.dataset_id
        / "revisions"
        / latest["revision"]
    ).resolve()
    if Path(latest["path"]).resolve() != base:
        raise ValueError("核心基准登记路径与版本身份不一致")
    manifest = read_json(base / "manifest.json")
    old_end = date.fromisoformat(manifest["request"]["end_exclusive"])
    end = target + timedelta(days=1)
    if old_end > end:
        raise ValueError("核心基准版本包含目标日之后的日期")
    parent = _validated_revision(settings, base, latest["revision"], old_end)
    if old_end == end:
        return {"updated": False, **parent}
    try:
        install_shared_proxy()
        adapter = get_data_source(SOURCE)
        path, published = adapter.update(
            settings,
            DatasetUpdateRequest(
                dataset_id=catalog.dataset_id,
                base_revision=latest["revision"],
                end_exclusive=end,
            ),
        )
        audit = adapter.audit(path)
        if audit.get("status") != "passed":
            raise ValueError("新核心基准版本审计未通过")
        result = _validated_revision(settings, path, published["revision"], end)
        registry.register_dataset(published, "passed", path)
    except Exception as exc:
        exc.last_audited_version = {  # type: ignore[attr-defined]
            **parent,
            "dataset_id": catalog.dataset_id,
            "end_exclusive": old_end.isoformat(),
        }
        raise
    return {"updated": True, **result}


def maintain_benchmarks(
    settings: Settings | None = None, *, once: bool = False, poll_seconds: int = 300
) -> dict[str, Any]:
    """兼容显式单次补跑，长期维护统一由 data maintain-all 承担。"""
    if not once:
        raise ValueError("长期维护已统一，请运行 qrs data maintain-all")
    if not 60 <= poll_seconds <= 3600:
        raise ValueError("维护间隔参数必须位于60至3600秒")
    from .scheduler import run_pipeline

    result = run_pipeline(settings or get_settings(), "benchmark")
    if result["state"] != "succeeded" or result["worker_exit_code"] != 0:
        raise RuntimeError(result["error_summary"] or "数据工作进程未正常完成")
    return result


def _failure_status(
    settings: Settings,
    target: date | None,
    poll_seconds: int,
    exc: Exception,
    previous: dict[str, Any],
    *,
    retry: bool = True,
) -> dict[str, Any]:
    """保存当前失败、最近审计版与下一次尝试时间，失败证据由来源工件追溯。"""
    proxy = os.environ.get("HTTPS_PROXY", "")
    secrets = credentials(settings)
    if proxy:
        secrets["SHARED_PROXY"] = proxy
        password = urlsplit(proxy).password
        if password:
            secrets["SHARED_PROXY_PASSWORD"] = password
    now = datetime.now(UTC)
    target_day = target.isoformat() if target else None
    same_target = (
        previous.get("failure_target_date", previous.get("target_date")) == target_day
    )
    count = (int(previous.get("consecutive_failures", 0)) if same_target else 0) + 1
    retryable = isinstance(exc, BenchmarkUpstreamUnavailable)
    failure = {
        "state": "failed",
        "phase": MaintenancePhase.RETRY_WAIT
        if retryable and retry
        else MaintenancePhase.FAILED,
        "source_id": SOURCE,
        "updated_at": now.isoformat(),
        "heartbeat_at": now.isoformat(),
        "target_date": target_day,
        "failure_target_date": target_day,
        "last_attempt_at": previous.get("last_attempt_at", now.isoformat()),
        "last_failure_at": now.isoformat(),
        "last_failure": {"error_type": type(exc).__name__, "at": now.isoformat()},
        "poll_seconds": poll_seconds,
        "attempt_in_progress": False,
        "error_type": type(exc).__name__,
        "message": safe_error(exc, secrets)[:2000],
        "retryable": retryable,
        "consecutive_failures": count,
        "failure_started_at": previous.get("failure_started_at", now.isoformat())
        if same_target
        else now.isoformat(),
    }
    if retryable and retry:
        delay = min(3600, poll_seconds * 2 ** min(count - 1, 6))
        failure["next_retry_at"] = (now + timedelta(seconds=delay)).isoformat()
    parent = getattr(exc, "last_audited_version", None)
    if parent is None:
        parent = previous.get("last_audited_version")
    if parent is None and previous.get("revision"):
        parent = {
            key: previous[key]
            for key in (
                "revision",
                "manifest_sha256",
                "quality_sha256",
                "last_dates",
                "end_exclusive",
            )
            if key in previous
        }
    if parent:
        failure["last_audited_version"] = parent
        for key in (
            "dataset_id",
            "revision",
            "manifest_sha256",
            "quality_sha256",
            "last_dates",
        ):
            if key in parent:
                failure[key] = parent[key]
    if evidence_path := getattr(exc, "evidence_path", None):
        failure["evidence_path"] = evidence_path
    return failure
