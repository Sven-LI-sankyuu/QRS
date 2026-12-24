"""构造 SEC 全量目录核对与新 accession 增量原文获取配方。

每次刷新完整目录、历史分片及 Company Facts；不可变原文独立复制到新版本，
保存父 manifest 摘要与事实变化，旧实验继续使用原 revision。
"""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.sources.provider_contracts import IngestRequest
from qrs.io import read_json, write_json


def validate_parent(parent: Path, request: IngestRequest) -> dict[str, Any]:
    """验证父版本完整性及更新定义，拒绝改变原覆盖或映射。"""
    from qrs.data.pipelines.ingestion import _validated_snapshot

    manifest, _ = _validated_snapshot(parent)
    previous = IngestRequest.model_validate(manifest["request"])
    if previous.query.kind != "sec_financial" or request.query.kind != "sec_financial":
        raise ValueError("SEC 父版本必须为财务档案")
    before = previous.query.model_dump(mode="json")
    after = request.query.model_dump(mode="json")
    before.pop("end_exclusive")
    after.pop("end_exclusive")
    if before != after or request.query.end_exclusive < previous.query.end_exclusive:
        raise ValueError("SEC 更新必须保持原定义和起点，终点只能保持或延长")
    return manifest


def build_update_request(
    settings: Settings, dataset_id: str, revision: str, end: date
) -> IngestRequest:
    """从精确父版本继承全部参数，构造重复运行也有确定行为的更新。"""
    from qrs.data.assets.paths import resolve_dataset

    parent = resolve_dataset(settings, "sec", dataset_id, revision)
    manifest = read_json(parent / "manifest.json")
    raw = manifest["request"]
    query = {**raw["query"], "end_exclusive": str(end)}
    # 新终点只改变请求范围；关系的历史证据仍保持原冻结区间。
    if any(end > date.fromisoformat(item["valid_to"]) for item in query["issuers"]):
        raise ValueError("新终点超出已冻结证券关系，需要核实关系后新建完整配置")
    request = IngestRequest.model_validate(
        {**raw, "query": query, "parent_revision": revision}
    )
    validate_parent(parent, request)
    return request


def reuse_parent_documents(root: Path, request: IngestRequest, cik: str) -> None:
    """按发行人复制父原文和已校验检查点，API 输入继续刷新。"""
    from qrs.data.pipelines.ingestion import _verify_files

    parent = root.parent.parent / "revisions" / str(request.parent_revision)
    manifest = validate_parent(parent, request)
    for entry in manifest["entries"]:
        if entry["chunk"]["subject"] != cik:
            continue
        _verify_files(parent, entry)
        for artifact in entry["files"]:
            if not artifact["path"].startswith("sec/") or artifact["path"].endswith(
                ".json"
            ):
                continue
            source = parent / artifact["path"]
            target = root / artifact["path"]
            if target.exists():
                continue
            checkpoint = read_json(source.with_name(source.name + ".download.json"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            write_json(target.with_name(target.name + ".download.json"), checkpoint)


def compare_parent(
    root: Path, request: IngestRequest, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    """比较原始事实内容，保存新增、未变及本次接口不再返回的事实。"""
    parent = root.parent.parent / "revisions" / str(request.parent_revision)
    manifest = validate_parent(parent, request)
    old = {
        fact
        for entry in manifest["entries"]
        for fact in pd.read_parquet(
            parent / "chunks" / f"{entry['chunk']['key']}.parquet"
        )["fact_id"]
    }
    new = {
        fact
        for entry in entries
        for fact in pd.read_parquet(
            root / "chunks" / f"{entry['chunk']['key']}.parquet"
        )["fact_id"]
    }
    return {
        "policy": "full_api_reconciliation_with_immutable_document_reuse",
        "unchanged_facts": len(old & new),
        "new_or_changed_facts": len(new - old),
        "no_longer_returned_facts": len(old - new),
        "removed_fact_ids": sorted(old - new),
        "new_fact_ids": sorted(new - old),
    }
