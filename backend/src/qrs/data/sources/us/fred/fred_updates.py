"""构造 FRED 增量配方并核对父版本事实。

常规更新只请求最近的版本窗口，完整观察区间仍用于捕获旧月份修订；
本地前缀与原始响应共同生成独立新版本，定期全量核对更早的档案变化。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from qrs.config import Settings
from qrs.data.sources.provider_contracts import (
    FredHistoryQuery,
    IngestRequest,
    RequestChunk,
    SafeId,
)
from qrs.io import sha256_file


def parent_state(
    path: Path, request: IngestRequest, chunk: RequestChunk
) -> dict[str, Any]:
    """冻结已审计父表，供增量合并使用并由审计重新核对。"""
    from .fred import load_history

    frame, manifest = load_history(path)
    query = request.query
    if not isinstance(query, FredHistoryQuery) or query.incremental_start is None:
        raise ValueError("父事实只用于 FRED 增量窗口")
    if manifest["revision"] != request.parent_revision:
        raise ValueError("FRED 增量父版本身份不匹配")
    cutoff = date.fromisoformat(manifest["request"]["query"]["realtime_end"])
    previous = IngestRequest.model_validate(manifest["request"]).query
    fixed = (
        "start",
        "series_ids",
        "realtime_start",
        "definition_version",
        "units",
        "output_type",
        "availability_policy",
    )
    if any(getattr(query, key) != getattr(previous, key) for key in fixed):
        raise ValueError("FRED 增量改变父版本定义")
    if query.realtime_end < cutoff or query.end_exclusive < previous.end_exclusive:
        raise ValueError("FRED 增量缩小父版本范围")
    last_full = date.fromisoformat(
        manifest.get("last_full_reconciliation", str(cutoff))
    )
    if (query.realtime_end - last_full).days >= 30:
        raise ValueError("FRED 增量已满 30 天，请执行全量核对")
    if query.incremental_start > cutoff:
        raise ValueError("增量窗口必须与父版本截止日重叠")
    fields = ["date", "realtime_start", "realtime_end", "source_value", "retrieved_at"]
    rows = frame.loc[frame["source_series_id"].eq(chunk.subject), fields]
    return {
        "parent_revision": request.parent_revision,
        "parent_manifest_sha256": sha256_file(path / "manifest.json"),
        "realtime_start": str(query.incremental_start),
        "records": [
            {key: str(value) for key, value in row.items()}
            for row in rows.to_dict("records")
        ],
    }


def build_update_request(
    settings: Settings,
    dataset_id: str,
    base_revision: str,
    end_exclusive: date,
    *,
    realtime_end: date | None = None,
    overlap_days: int = 45,
    full_reconciliation: bool = False,
) -> IngestRequest:
    """从父合同生成配方，每隔 30 个版本日执行一次全量核对。"""
    from .fred import load_history

    # 身份先通过严格合同验证，再用于文件系统路径。
    TypeAdapter(SafeId).validate_python(dataset_id)
    TypeAdapter(SafeId).validate_python(base_revision)
    path = (
        settings.data_sources_root
        / "fred"
        / "datasets"
        / dataset_id
        / "revisions"
        / base_revision
    )
    _, manifest = load_history(path)
    value = manifest["request"].copy()
    query = value["query"].copy()
    previous_end = date.fromisoformat(query["realtime_end"])
    cutoff = realtime_end or end_exclusive - timedelta(days=1)
    if cutoff < previous_end or end_exclusive < date.fromisoformat(
        query["end_exclusive"]
    ):
        raise ValueError("更新截止日不能缩小父版本覆盖")
    if not 7 <= overlap_days <= 365:
        raise ValueError("overlap_days 必须在 7 至 365 天之间")
    last_full = date.fromisoformat(
        manifest.get("last_full_reconciliation", str(previous_end))
    )
    full = full_reconciliation or (cutoff - last_full).days >= 30
    query.update(
        end_exclusive=str(end_exclusive),
        realtime_end=str(cutoff),
        update_policy="incremental_with_periodic_full_reconciliation",
        incremental_start=None
        if full
        else str(
            max(
                date.fromisoformat(query["realtime_start"]),
                previous_end - timedelta(days=overlap_days - 1),
            )
        ),
    )
    value.update(query=query, parent_revision=base_revision)
    return IngestRequest.model_validate(value)
