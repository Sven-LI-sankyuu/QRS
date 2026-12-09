"""增量维护 Massive 小时与分钟来源，复用公共分块、审计和发布合同。

只获取父版本末尾的重叠窗口及新增日期；窗口外历史复制到独立新版本。
合并原始响应时明确保留每段真实请求及裁剪边界，按供应商当前窗口替换，
记录新增、修订和删除。获取中断可显式恢复，父版本始终保持不可变。
"""

from __future__ import annotations

import gzip
import json
import secrets as random_secrets
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic import TypeAdapter

from qrs.config import Settings
from qrs.data.pipelines.ingestion import (
    SNAPSHOT_SCHEMA,
    _digest,
    _paths,
    _pipeline_identity,
    _validated_snapshot,
    _verify_files,
    _write_chunk,
)
from qrs.data.sources.provider_contracts import (
    IngestRequest,
    MassiveBarsQuery,
    RequestChunk,
    SafeId,
    plan_chunks,
)
from qrs.data.sources.providers import fetch_chunk, normalize_chunk, validate_chunk
from qrs.data.transport.provider_transport import credentials, safe_error
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock

RevisionPolicy = Literal["replace_overlap", "fail_on_revision"]
VALUE_COLUMNS = ["open", "high", "low", "close", "volume", "vwap", "transactions"]


def normalize_reconciled_chunk(
    request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> pd.DataFrame:
    """从完整原始响应和连续裁剪区间复算合并表，拒绝跳段或重叠。"""
    cursor = chunk.start
    frames = []
    for segment in payload["segments"]:
        original = RequestChunk.model_validate(segment["chunk"])
        start, end = (
            date.fromisoformat(segment["start"]),
            date.fromisoformat(segment["end_exclusive"]),
        )
        raw = segment["payload"]
        if (
            original.subject != chunk.subject
            or start != cursor
            or not original.start <= start < end <= original.end_exclusive
            or end > chunk.end_exclusive
            or raw["capture_level"] != "raw_response"
        ):
            raise ValueError("增量原始响应片段身份或覆盖不一致")
        frame = normalize_chunk(request, original, raw)
        frames.append(
            frame.loc[(frame.session_date >= start) & (frame.session_date < end)]
        )
        cursor = end
    if cursor != chunk.end_exclusive or not frames:
        raise ValueError("增量片段没有完整覆盖逻辑请求块")
    result = pd.concat(frames, ignore_index=True)
    validate_chunk(request, chunk, result)
    return result


def _segments(chunk: RequestChunk, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """展开已合并的证据，避免多次更新产生递归嵌套。"""
    if payload["capture_level"] == "reconciled_raw_response":
        return payload["segments"]
    if payload["capture_level"] != "raw_response":
        raise ValueError("父块必须保存 Massive 原始响应")
    return [
        {
            "chunk": chunk.model_dump(mode="json"),
            "start": str(chunk.start),
            "end_exclusive": str(chunk.end_exclusive),
            "payload": payload,
        }
    ]


def _compare(old: pd.DataFrame, new: pd.DataFrame) -> dict[str, Any]:
    """核对时间键和全部价格、成交量及可选字段，保存修订与删除的完整数值。"""
    left = old.set_index("bar_start")[VALUE_COLUMNS]
    right = new.set_index("bar_start")[VALUE_COLUMNS]
    common = left.index.intersection(right.index)
    same = (
        left.loc[common].eq(right.loc[common])
        | (left.loc[common].isna() & right.loc[common].isna())
    ).all(axis=1)
    modified = common[~same]
    removed = left.index.difference(right.index)
    changes = []
    for kind, keys in (("modified", modified), ("removed", removed)):
        for key in keys:
            before = {
                "bar_start": key.isoformat(),
                **{
                    name: None if pd.isna(value) else value
                    for name, value in left.loc[key].to_dict().items()
                },
            }
            after = (
                {
                    "bar_start": key.isoformat(),
                    **{
                        name: None if pd.isna(value) else value
                        for name, value in right.loc[key].to_dict().items()
                    },
                }
                if kind == "modified"
                else None
            )
            changes.append(
                {
                    "kind": kind,
                    "bar_start": key.isoformat(),
                    "before": before,
                    "after": after,
                }
            )
    return {
        "added": len(right.index.difference(left.index)),
        "modified": len(modified),
        "removed": len(removed),
        "unchanged": int(same.sum()),
        "changes": changes,
    }


def audit_update_manifest(manifest: dict[str, Any]) -> None:
    """核对逐块差异、汇总和父子行数恒等式，读取新版本无需依赖父目录。"""
    recipe = manifest["update"]
    if (
        manifest["parent_revision"] != recipe["parent_revision"]
        or manifest["parent_manifest_sha256"] != recipe["parent_manifest_sha256"]
    ):
        raise ValueError("增量父版本身份声明不一致")
    keys = ("added", "modified", "removed", "unchanged")
    totals = dict.fromkeys(keys, 0)
    for entry in manifest["entries"]:
        comparison = entry["update_comparison"]
        if any(type(comparison[key]) is not int or comparison[key] < 0 for key in keys):
            raise ValueError("增量差异数量无效")
        changes = comparison["changes"]
        if any(change["kind"] not in {"modified", "removed"} for change in changes):
            raise ValueError("增量差异类型无效")
        if len({change["bar_start"] for change in changes}) != len(changes):
            raise ValueError("增量差异键重复")
        if any(
            sum(change["kind"] == kind for change in changes) != comparison[kind]
            for kind in ("modified", "removed")
        ):
            raise ValueError("增量差异明细与数量不一致")
        if (
            entry["rows"]
            != comparison["added"] + comparison["modified"] + comparison["unchanged"]
        ):
            raise ValueError("增量块行数与差异不一致")
        for key in keys:
            totals[key] += comparison[key]
    if totals != manifest["update_comparison"]:
        raise ValueError("增量差异汇总不一致")
    if (
        manifest["row_count"]
        != recipe["parent_row_count"] + totals["added"] - totals["removed"]
    ):
        raise ValueError("增量父子版本行数不一致")
    if recipe["revision_policy"] == "fail_on_revision" and (
        totals["modified"] or totals["removed"]
    ):
        raise ValueError("严格修订策略下仍然发布了修订")


def _copy_chunk(
    parent: Path, staging: Path, original: dict[str, Any], chunk: RequestChunk
) -> dict[str, Any]:
    """独立复制未受影响的历史文件，重编号后重新保存文件摘要和复制血缘。"""
    files = []
    for suffix in ("json.gz", "parquet"):
        old = parent / "chunks" / f"{original['chunk']['key']}.{suffix}"
        new = staging / "chunks" / f"{chunk.key}.{suffix}"
        new.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old, new)
        files.append(
            {"path": str(new.relative_to(staging)), "sha256": sha256_file(new)}
        )
    return {
        **original,
        "chunk": chunk.model_dump(mode="json"),
        "files": files,
        "copied_from": {"revision": parent.name, "chunk": original["chunk"]},
        "update_comparison": {
            "added": 0,
            "modified": 0,
            "removed": 0,
            "unchanged": original["rows"],
            "changes": [],
        },
    }


def _refresh_chunk(
    settings: Settings,
    parent: Path,
    staging: Path,
    request: IngestRequest,
    chunk: RequestChunk,
    original: dict[str, Any] | None,
    refresh_start: date,
    secret_values: dict[str, str],
) -> dict[str, Any]:
    """获取窗口部分，保留窗口前证据，并核对完整逻辑块的变更。"""
    start = max(chunk.start, refresh_start)
    delta = RequestChunk(
        key=chunk.key,
        subject=chunk.subject,
        start=start,
        end_exclusive=chunk.end_exclusive,
    )
    payload = fetch_chunk(settings, request, delta, secret_values)
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    for secret in secret_values.values():
        encoded = encoded.replace(secret, "[redacted]")
    payload = json.loads(encoded)
    segments = []
    before = None
    if original is not None:
        old_chunk = RequestChunk.model_validate(original["chunk"])
        old_payload = json.loads(
            gzip.decompress(
                (parent / "chunks" / f"{old_chunk.key}.json.gz").read_bytes()
            )
        )
        before = pd.read_parquet(parent / "chunks" / f"{old_chunk.key}.parquet")
        for segment in _segments(old_chunk, old_payload):
            end = min(date.fromisoformat(segment["end_exclusive"]), start)
            if date.fromisoformat(segment["start"]) < end:
                segments.append({**segment, "end_exclusive": str(end)})
    if start > chunk.start and not segments:
        raise ValueError("重叠窗口前缺少父版本历史证据")
    segments.extend(_segments(delta, payload))
    combined = {
        "capture_level": "reconciled_raw_response",
        "segments": segments,
        "retrieved_at": payload["retrieved_at"],
        "warnings": payload["warnings"],
    }
    frame = normalize_chunk(request, chunk, combined)
    if before is None:
        before = frame.iloc[:0]
    comparison = _compare(before, frame)
    entry = _write_chunk(staging, request, chunk, combined)
    entry["update_comparison"] = comparison
    return entry


def update_massive(
    settings: Settings,
    dataset_id: str,
    base_revision: str,
    end_exclusive: date,
    *,
    overlap_days: int = 45,
    revision_policy: RevisionPolicy = "replace_overlap",
    resume: str | None = None,
    max_chunks: int | None = None,
) -> dict[str, Any]:
    """创建自包含完整新版本；只下载重叠与新增区间，支持相同配方断点恢复。"""
    TypeAdapter(SafeId).validate_python(dataset_id)
    TypeAdapter(SafeId).validate_python(base_revision)
    if not 1 <= overlap_days <= 365 or revision_policy not in {
        "replace_overlap",
        "fail_on_revision",
    }:
        raise ValueError("重叠天数或修订策略无效")
    if max_chunks is not None and max_chunks < 1:
        raise ValueError("max_chunks 必须为正整数")
    parent = (
        settings.data_sources_root
        / "massive"
        / "datasets"
        / dataset_id
        / "revisions"
        / base_revision
    )
    previous, _ = _validated_snapshot(parent)
    previous_request = IngestRequest.model_validate(previous["request"])
    query = previous_request.query
    if (
        not isinstance(query, MassiveBarsQuery)
        or previous["source_id"] != "massive"
        or previous["dataset_id"] != dataset_id
        or previous["revision"] != base_revision
    ):
        raise ValueError("父版本身份与 Massive 更新请求不一致")
    if end_exclusive < query.end_exclusive:
        raise ValueError("增量更新不能缩短父版本覆盖范围")
    today = datetime.now(ZoneInfo("America/New_York")).date()
    if end_exclusive > today:
        raise ValueError("Basic 日终更新只接受已结束的纽约市场日期")
    refresh_start = max(query.start, query.end_exclusive - timedelta(days=overlap_days))
    history_floor = (pd.Timestamp(today) - pd.DateOffset(years=2)).date()
    if refresh_start <= history_floor:
        raise ValueError(
            "重叠起点接近或超出 Basic 两年权限；"
            "请明确扩大账号权限或改变重叠窗口，旧历史仍保留"
        )
    for entry in previous["entries"]:
        _verify_files(parent, entry)
    recipe = {
        "parent_revision": base_revision,
        "parent_manifest_sha256": sha256_file(parent / "manifest.json"),
        "parent_end_exclusive": str(query.end_exclusive),
        "parent_row_count": previous["row_count"],
        "refresh_start": str(refresh_start),
        "end_exclusive": str(end_exclusive),
        "overlap_days": overlap_days,
        "revision_policy": revision_policy,
    }
    request = IngestRequest.model_validate(
        {
            **previous_request.model_dump(mode="json"),
            "query": {
                **query.model_dump(mode="json"),
                "end_exclusive": str(end_exclusive),
            },
        }
    )
    revision = (
        resume or f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{random_secrets.token_hex(3)}"
    )
    staging, destination = _paths(settings, request, revision)
    pipeline = _pipeline_identity("massive")
    chunks = plan_chunks(request)
    old_chunks = {
        (entry["chunk"]["subject"], entry["chunk"]["start"]): entry
        for entry in previous["entries"]
    }
    with exclusive_lock(staging.parent / f"{revision}.lock"):
        if destination.exists():
            manifest = read_json(destination / "manifest.json")
            if manifest.get("update") != recipe or manifest["request_hash"] != _digest(
                request.model_dump(mode="json")
            ):
                raise ValueError("已发布增量版本与恢复配方不一致")
            return {
                "status": "published",
                "revision": revision,
                "path": str(destination),
                "manifest": manifest,
            }
        if resume:
            state = read_json(staging / "progress.json")
            if (
                state["update"] != recipe
                or state["pipeline"] != pipeline
                or state["request_hash"] != _digest(request.model_dump(mode="json"))
            ):
                raise ValueError("增量恢复配方、父版本、代码或依赖已经改变")
            if state["planned_chunks"] != [
                chunk.model_dump(mode="json") for chunk in chunks
            ]:
                raise ValueError("增量恢复分块计划已经改变")
        else:
            staging.mkdir(parents=True, exist_ok=False)
            state = {
                "schema_version": SNAPSHOT_SCHEMA,
                "source_id": "massive",
                "dataset_id": dataset_id,
                "revision": revision,
                "created_at": datetime.now(UTC).isoformat(),
                "request": request.model_dump(mode="json"),
                "request_hash": _digest(request.model_dump(mode="json")),
                "pipeline": pipeline,
                "planned_chunks": [chunk.model_dump(mode="json") for chunk in chunks],
                "update": recipe,
                "completed": {},
            }
            write_json(staging / "progress.json", state)
        known = {chunk.key: chunk for chunk in chunks}
        for key, entry in state["completed"].items():
            if key not in known or entry["chunk"] != known[key].model_dump(mode="json"):
                raise ValueError("增量完成记录不属于冻结计划")
            _verify_files(staging, entry)
        processed = 0
        secret_values = credentials(settings)
        try:
            for chunk in chunks:
                if chunk.key in state["completed"]:
                    continue
                if max_chunks is not None and processed >= max_chunks:
                    break
                parent_entry = old_chunks.get((chunk.subject, str(chunk.start)))
                if chunk.end_exclusive <= refresh_start:
                    if parent_entry is None or parent_entry["chunk"][
                        "end_exclusive"
                    ] != str(chunk.end_exclusive):
                        raise ValueError("窗口外历史缺少完整父块")
                    entry = _copy_chunk(parent, staging, parent_entry, chunk)
                else:
                    entry = _refresh_chunk(
                        settings,
                        parent,
                        staging,
                        request,
                        chunk,
                        parent_entry,
                        refresh_start,
                        secret_values,
                    )
                    difference = entry["update_comparison"]
                    if revision_policy == "fail_on_revision" and (
                        difference["modified"] or difference["removed"]
                    ):
                        write_json(
                            staging / "revision_conflict.json",
                            {
                                "chunk": chunk.model_dump(mode="json"),
                                "comparison": difference,
                            },
                        )
                        raise ValueError(
                            "重叠窗口发现供应商修订或删除；严格修订策略拒绝发布"
                        )
                state["completed"][chunk.key] = entry
                write_json(staging / "progress.json", state)
                processed += 1
        except Exception as exc:
            message = safe_error(exc, secret_values)
            write_json(
                staging / "failure.json",
                {
                    "revision": revision,
                    "at": datetime.now(UTC).isoformat(),
                    "error": message,
                },
            )
            raise RuntimeError(
                f"增量获取失败，revision={revision} 可显式恢复；{message}"
            ) from None
        if len(state["completed"]) != len(chunks):
            return {
                "status": "incomplete",
                "revision": revision,
                "completed_chunks": len(state["completed"]),
                "total_chunks": len(chunks),
            }
        entries = [state["completed"][chunk.key] for chunk in chunks]
        manifest = {
            key: value
            for key, value in state.items()
            if key not in {"completed", "planned_chunks"}
        }
        manifest.update(
            data_kind="equity_bars",
            research_ready=False,
            availability_policy="retrieved_at",
            entries=entries,
            row_count=sum(entry["rows"] for entry in entries),
            chunk_count=len(chunks),
            completed_at=datetime.now(UTC).isoformat(),
            update_mode="overlap_reconciliation",
            parent_revision=base_revision,
            parent_manifest_sha256=recipe["parent_manifest_sha256"],
            update_comparison={
                key: sum(entry["update_comparison"][key] for entry in entries)
                for key in ("added", "modified", "removed", "unchanged")
            },
        )
        write_json(staging / "manifest.json", manifest)
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(destination)
        return {
            "status": "published",
            "revision": revision,
            "path": str(destination),
            "manifest": manifest,
        }
