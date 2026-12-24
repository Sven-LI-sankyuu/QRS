"""从已发布的盘后观察读取市场宽度，查询和看盘均不触发网络请求。"""

import hashlib
import json
from datetime import date, timedelta

import pandas as pd

from qrs.data.assets.feed_evidence import feed_manifest, read_operation
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import ReadonlyDataIndex
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.query.data_feeds import DataFeedQuery

FEED_ID = "tencent.cn_breadth.snapshot"


@read_operation
def market_breadth(settings, session_date, *, include_beijing=True, revision=None):
    """返回沪深或沪深京观察家数及采集区间，缺日期时保持未覆盖。"""
    registry = ReadonlyDataIndex(settings)
    versions = (
        [feed_version(registry, FEED_ID, revision)]
        if revision
        else DataFeedQuery(settings, registry).revisions(history=True, feed_id=FEED_ID)
    )
    for row in versions:
        if (
            row["feed_id"] != FEED_ID
            or not row["start"] <= session_date < row["end_exclusive"]
        ):
            continue
        from qrs.data.research.input import frozen_feed_contract

        _, manifest = frozen_feed_contract(
            settings, f"{FEED_ID}@{row['revision']}", require_research=False
        )
        frame = read_feed_frame(
            registry,
            FEED_ID,
            row["revision"],
            symbols=manifest["symbols"],
            start=session_date,
            end_exclusive=str(date.fromisoformat(session_date) + timedelta(days=1)),
            fixed_membership=False,
            allow_missing_symbols=True,
        )
        if frame.empty:
            continue
        epoch = frame.collection_started_at.max()
        epochs = frame.collection_started_at.nunique()
        frame = frame.loc[frame.collection_started_at.eq(epoch)].copy()
        if frame.symbol.duplicated().any():
            raise ValueError("已发布观察的批次或主体键不一致")
        from qrs.data.assets.feed_batches import (
            entry_evidence,
            key_tokens,
            source_references,
        )

        publications = frame.attrs.get("qrs_publications", {})
        used = set()
        if publications:
            selected_keys = key_tokens(frame, manifest["contract"]["key_columns"])
            used = {publications[key] for key in selected_keys if key in publications}

        references = source_references(
            settings,
            manifest,
            start=pd.Timestamp(session_date, tz="Asia/Shanghai").tz_convert("UTC"),
            end=pd.Timestamp(session_date, tz="Asia/Shanghai").tz_convert("UTC")
            + pd.Timedelta(days=1),
            publication_ids=used or None,
        )
        latest_entry = None
        if manifest.get("fact_batches"):
            entries = [
                entry
                for entry in manifest["partitions"]
                if entry.get("publication_id") in used
            ]
            latest_entry = max(
                entries,
                key=lambda entry: entry.get(
                    "evidence_order", entry.get("publication_order", 0)
                ),
            )
            references = entry_evidence(
                settings.storage_root / "data_feeds" / FEED_ID, latest_entry
            ).get("source_refs", [])
        audits = [
            ref
            for ref in references
            if "audit_fields" in ref
            and "evidence_path" in ref
            and ref.get("session_date") == session_date
        ]
        matched = [
            ref
            for ref in audits
            if ref.get("collection_started_at")
            and pd.Timestamp(ref["collection_started_at"]) == epoch
        ]
        if not matched and epochs == 1 and len(audits) == 1:
            raw_epochs = {
                pd.Timestamp(ref["collection_started_at"])
                for ref in references
                if "raw_path" in ref
                and "collection_started_at" in ref
                and pd.Timestamp(ref["collection_started_at"])
                .tz_convert("Asia/Shanghai")
                .date()
                .isoformat()
                == session_date
            }
            if raw_epochs == {epoch}:
                matched = audits
        if len(matched) != 1:
            raise ValueError("已发布观察缺少对应完整批次的唯一审计")
        audit = matched[0]
        with open_verified_dataset_file(
            settings.storage_root, audit["evidence_path"], audit["sha256"]
        ) as handle:
            witness = json.load(handle)
        if witness["unique_records"] != len(frame) or set(witness["audit_fields"]) != {
            "code",
            "stock_type",
            "state",
            "zxj",
            "zd",
        }:
            raise ValueError("已发布观察与统计范围审计不一致")
        fact_digest = hashlib.sha256(
            frame.sort_values("symbol")
            .reset_index(drop=True)
            .to_json(orient="split", date_format="iso", date_unit="ns")
            .encode()
        ).hexdigest()
        origin = row["revision"]
        if latest_entry is not None:
            origin = latest_entry.get("evidence_revision") or origin
        else:
            for candidate in reversed(versions):
                if any(
                    ref.get("sha256") == audit["sha256"]
                    for ref in feed_manifest(candidate).get("source_refs", [])
                ):
                    origin = candidate["revision"]
                    break
        if not include_beijing:
            frame = frame.loc[frame.market.isin(["sh", "sz"])]
        counts = frame.direction.value_counts()
        return dict(
            reference=f"{FEED_ID}@{origin}",
            batch_id=hashlib.sha256(
                (epoch.isoformat() + audit["sha256"] + fact_digest).encode()
            ).hexdigest(),
            audit_sha256=audit["sha256"],
            scope="沪深京A股响应范围" if include_beijing else "沪深A股响应范围",
            observed=len(frame),
            counts={
                key: int(counts.get(key, 0))
                for key in ["up", "down", "flat", "suspended", "unknown"]
            },
            collection_started_at=frame.collection_started_at.min().isoformat(),
            collection_finished_at=frame.collection_finished_at.max().isoformat(),
            business_date_evidence="上游未提供业务日期，时间表示本轮盘后观察区间",
            membership_evidence="分页去重与上游总数核对；未独立证明证券成员全集",
        )
    return None
