"""从同一已取齐批次的原件复审腾讯快照，保留原采集时刻并另记发布回执。

解析或类型核验修复后可以复用完整批次；缺页、跨批拼接、摘要损坏和统计
冲突仍须失败。原失败记录和原件不改写，本入口不发出网络请求。
"""

import json
import re
from uuid import uuid4

import pandas as pd

from qrs.data.assets.access import check_feed_access
from qrs.data.assets.feed_merge import feed_root, merge_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.instruments.calendar import calendar_for_range
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.quality.feed_validation import snapshot_difference
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock

from .breadth import AUDIT_FIELDS, FEED_ID, URL, normalize_snapshot

BSE_SCOPE_EVIDENCE = "https://www.bse.cn/jygl_list/200021626.html"


def _read_batch(settings, source_run):
    """逐页核验同批时钟、规范请求、原件摘要、重叠成员与统计字段。"""
    source_id = source_run["run_id"]
    checkpoint = settings.storage_root / "data_ops/runs" / source_id / "pages.json"
    pages = read_json(checkpoint)["pages"]
    if not pages:
        raise ValueError("TENCENT_MISSING_PAGE：原件批次为空")
    began = pd.Timestamp(pages[0]["collection_started_at"])
    if began.tzinfo is None:
        raise ValueError("TENCENT_INVALID_TIME：原采集时刻缺少时区")
    session = began.tz_convert("Asia/Shanghai").date().isoformat()
    calendar = calendar_for_range("XSHG", session, session)
    if (
        source_run["target_date"] != session
        or not calendar.is_session(session)
        or began < calendar.session_close(session)
    ):
        raise ValueError("TENCENT_INVALID_TIME：原采集不属于目标日盘后观察")
    previous, seen, changes = [], {}, []
    total, received, complete = None, began, False
    for index, source in enumerate(pages):
        check_feed_access(settings, FEED_ID, "read", manifest=source)
        params = dict(
            _appver="11.17.0",
            board_code="aStock",
            sort_type="price",
            direct="down",
            offset=index * 160,
            count=200,
        )
        current_clock = pd.Timestamp(source["retrieved_at"])
        if (
            complete
            or source["request"] != params
            or source["url"] != URL
            or pd.Timestamp(source["collection_started_at"]) != began
        ):
            raise ValueError("TENCENT_BATCH_MISMATCH：请求或采集时钟不属于同一批")
        if (
            current_clock.tzinfo is None
            or current_clock < received
            or current_clock.tz_convert("Asia/Shanghai").date().isoformat() != session
        ):
            raise ValueError("TENCENT_INVALID_TIME：原件收件时钟无序或跨日")
        received = current_clock
        with open_verified_dataset_file(
            settings.storage_root, source["raw_path"], source["sha256"]
        ) as handle:
            raw = handle.read()
        if len(raw) != source["bytes"]:
            raise ValueError("TENCENT_INVALID_RAW：原件长度与回执不符")
        payload = json.loads(raw)
        if type(payload.get("code")) is not int or payload["code"] != 0:
            raise ValueError("TENCENT_INVALID_RESPONSE：原件不是成功响应")
        data = payload["data"]
        if type(data["total"]) is not int or type(data["offset"]) is not int:
            raise ValueError("TENCENT_INVALID_COUNT：总数和偏移须为整数")
        offset = params["offset"]
        current_total = int(data["total"])
        if total is None:
            total = current_total
        page = data["rank_list"]
        if (
            not 0 < total <= 20000
            or current_total != total
            or int(data["offset"]) != offset
            or len(page) != min(200, total - offset)
        ):
            raise ValueError("TENCENT_MISSING_PAGE：页边界、总数或页长度不符")
        if any(not AUDIT_FIELDS.keys() <= item.keys() for item in page):
            raise ValueError("TENCENT_MISSING_FIELD：原件缺少统计必需字段")
        codes = [item["code"] for item in page]
        if len(set(codes)) != len(codes) or previous and codes[:40] != previous[-40:]:
            raise ValueError("TENCENT_MOVING_PAGES：重叠成员或顺序不一致")
        for item in page:
            key = item["code"]
            if key in seen:
                difference = snapshot_difference(
                    seen[key], item, required_fields=AUDIT_FIELDS
                )
                if difference is not None:
                    difference.update(code=key, offset=offset)
                    if difference["conflicting_fields"]:
                        raise ValueError("TENCENT_DUPLICATE_CONFLICT：原件统计字段冲突")
                    changes.append(difference)
            else:
                seen[key] = item
        previous = codes
        complete = offset + len(page) == total
    if not complete or len(seen) != total:
        raise ValueError("TENCENT_INCOMPLETE_COVERAGE：原件未组成同轮完整分页")
    check_feed_access(settings, FEED_ID, "read", symbols=list(seen))
    frame = normalize_snapshot(list(seen.values()), began, received)
    audit = {
        "session_date": session,
        "collection_started_at": began.isoformat(),
        "collection_finished_at": received.isoformat(),
        "replayed_from": source_id,
        "audit_fields": list(AUDIT_FIELDS),
        "normalizer_version": "tencent-breadth-3",
        "bse_scope_evidence": BSE_SCOPE_EVIDENCE,
        "non_statistical_changes": changes,
        "pages": len(pages),
        "unique_records": len(seen),
    }
    return frame, pages, audit


def replay_snapshot(settings, source_id):
    """另建复审运行，完整原件经当前规则通过后才原子发布。"""
    if not re.fullmatch(r"snapshot-[0-9a-f]{32}", source_id):
        raise ValueError("复审必须引用精确 snapshot 采集编号")
    store = DataOpsStore(settings)
    source = store.run(source_id)
    if (
        source is None
        or source["source_id"] != "tencent"
        or source["dataset_key"] != "feed:" + FEED_ID
        or source["state"] == "running"
    ):
        raise ValueError("原采集身份不符或尚未结束")
    run_id = "snapshot-" + uuid4().hex
    root = settings.storage_root / "data_ops/runs" / run_id
    checkpoint = root / "pages.json"
    metadata = json.loads(source["metadata_json"])
    store.record_run_start(
        run_id,
        "feed:" + FEED_ID,
        pipeline_id=None,
        source_id="tencent",
        trigger="manual",
        target_date=source["target_date"],
        metadata={
            "feed_id": FEED_ID,
            "replayed_from": source_id,
            "scope": metadata.get("scope"),
        },
    )
    try:
        with exclusive_lock(feed_root(settings, FEED_ID) / "collect.lock", wait=True):
            frame, pages, audit = _read_batch(settings, source)
            audit_path = root / "audit.json"
            write_json(audit_path, audit)
            audit_ref = {
                "provider": "tencent",
                "session_date": source["target_date"],
                "collection_started_at": audit["collection_started_at"],
                "collection_finished_at": audit["collection_finished_at"],
                "audit_fields": list(AUDIT_FIELDS),
                "non_statistical_changes": len(audit["non_statistical_changes"]),
                "replayed_from": source_id,
                "evidence_path": str(audit_path.relative_to(settings.storage_root)),
                "sha256": sha256_file(audit_path),
            }
            result = merge_feed(
                settings,
                FEED_ID,
                frame,
                get_feed(FEED_ID, settings).contract(),
                source_refs=[*pages, audit_ref],
                eligibility="exploration",
            )
            write_json(
                checkpoint,
                {
                    "state": "published",
                    "pages": pages,
                    "replayed_from": source_id,
                    "revision": result["revision"],
                },
            )
            store.record_run_success(run_id, result["revision"])
            return {
                **result,
                "snapshot_run_id": run_id,
                "replayed_from": source_id,
                "requests": 0,
                "bytes": 0,
                "raw_bytes": sum(page["bytes"] for page in pages),
                "observed": len(frame),
                "non_statistical_changes": len(audit["non_statistical_changes"]),
            }
    except Exception as error:
        write_json(
            root / "failure.json",
            {
                "error_type": type(error).__name__,
                "reason": str(error),
                "replayed_from": source_id,
            },
        )
        store.record_run_failure(
            run_id,
            "SNAPSHOT_REPLAY_REJECTED",
            str(error),
            evidence_path=str(
                (root / "failure.json").relative_to(settings.storage_root)
            ),
            next_retry_at=None,
        )
        raise
