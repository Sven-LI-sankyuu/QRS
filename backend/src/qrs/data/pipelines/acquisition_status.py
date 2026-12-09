"""提供冻结获取请求的摘要和统一只读状态，不启动或恢复任务。"""

from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from qrs.data.sources.provider_contracts import ingestion_request_hash
from qrs.io import read_json


class AcquisitionStatus(StrEnum):
    """可持久确认的获取状态，最近失败由独立字段记录。"""

    INCOMPLETE = "incomplete"
    PUBLISHED = "published"


def acquisition_status(
    root: Path, *, expected_request_hash: str | None = None
) -> dict[str, Any]:
    """把精确身份的获取工件投影为 CLI 和目录共用的状态。"""
    published = root.parent.name == "revisions"
    if not published and root.parent.name != ".staging":
        raise ValueError("获取状态目录无效")
    state = read_json(root / ("manifest.json" if published else "progress.json"))
    identity = {
        "source_id": root.parents[3].name,
        "dataset_id": root.parents[1].name,
        "revision": root.name,
    }
    if any(state[key] != value for key, value in identity.items()):
        raise ValueError("获取状态与目录身份不一致")
    request_hash = state["request_hash"]
    if request_hash != ingestion_request_hash(state["request"]) or (
        expected_request_hash is not None and request_hash != expected_request_hash
    ):
        raise ValueError("状态查询配置与冻结请求不一致")
    entries = state["entries"] if published else list(state["completed"].values())
    failure_path = root / "failure.json"
    failure = read_json(failure_path) if failure_path.exists() else None
    if failure is not None and failure["revision"] != identity["revision"]:
        raise ValueError("获取失败记录与版本身份不一致")
    return {
        **identity,
        "status": AcquisitionStatus.PUBLISHED
        if published
        else AcquisitionStatus.INCOMPLETE,
        "request_hash": request_hash,
        "created_at": state["created_at"],
        "completed_at": state["completed_at"] if published else None,
        "completed_chunks": len(entries),
        "total_chunks": state["chunk_count"]
        if published
        else len(state["planned_chunks"]),
        "rows": sum(entry["rows"] for entry in entries),
        "last_completed_at": max(
            (entry["retrieved_at"] for entry in entries),
            key=datetime.fromisoformat,
            default=None,
        ),
        "last_failure": failure,
    }
