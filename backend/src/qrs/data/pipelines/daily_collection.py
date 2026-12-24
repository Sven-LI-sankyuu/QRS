"""按单一日线口径协调采集请求，从已审计分区核对逐标的交易日。

同源任务持锁后重新读覆盖；每次成功补取都独立核验并发布，因此后续任务
可直接复用已完成区间。上游适配器负责原件和来源证据，研究读取不调用采集。
"""

from collections.abc import Callable, Sequence
from datetime import date, timedelta
from itertools import groupby
from uuid import uuid4

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.access import (
    acquisition_scope,
    authorization_scope,
    check_feed_access,
)
from qrs.data.assets.feed_index import feed_version, publication_versions
from qrs.data.assets.feed_merge import feed_root, merge_feed, read_partition
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.index import DataIndex
from qrs.data.instruments.calendar import calendar_for_range
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock

DailyReader = Callable[[str, date, date], tuple[pd.DataFrame, dict]]


def collect_daily(
    settings: Settings,
    feed_id: str,
    symbols: Sequence[str],
    start: date,
    end_exclusive: date,
    fetch: DailyReader,
    *,
    eligibility: str = "exploration",
    revision_reason: str | None = None,
) -> dict:
    """补齐指定自然日期内的实际交易日，显式修订核对范围内每个历史值。"""
    definition = get_feed(feed_id, settings)
    if definition.frequency != "1d" or definition.calendar == "per_record":
        raise ValueError("有界采集要求单一交易日历的日线合同")
    if start >= end_exclusive or not symbols or len(set(symbols)) != len(symbols):
        raise ValueError("请求必须含非空日期范围和唯一标的")
    if eligibility not in {"research", "exploration"}:
        raise ValueError("采集必须声明用途资格")
    if revision_reason is not None and not revision_reason.strip():
        raise ValueError("修订必须记录具体原因")
    calendar = calendar_for_range(
        definition.calendar, start, end_exclusive - timedelta(days=1)
    )
    days = list(
        calendar.sessions_in_range(start, end_exclusive - timedelta(days=1)).date
    )
    if not days:
        raise ValueError("请求范围没有交易日")
    registry = DataIndex(settings)
    root = feed_root(settings, feed_id)
    request_id = uuid4().hex
    receipt = {
        "request_id": request_id,
        "feed_id": feed_id,
        "symbols": list(symbols),
        "start": str(start),
        "end_exclusive": str(end_exclusive),
        "revision_reason": revision_reason,
        "requests": [],
        "state": "running",
        "revision": None,
    }
    receipt_path = (
        settings.storage_root / "data_ops" / "collections" / (request_id + ".json")
    )
    with exclusive_lock(root / "collect.lock", wait=True):
        write_json(receipt_path, receipt)
        from qrs.data.sources.provider_contracts import ingestion_request_hash

        store = DataOpsStore(settings)
        run_id = "collect-" + request_id
        store.record_run_start(
            run_id,
            "feed:" + feed_id,
            pipeline_id=None,
            source_id=definition.provider,
            trigger="manual",
            target_date=str(days[-1]),
            metadata={
                "feed_id": feed_id,
                "authorization_scope": authorization_scope(settings, feed_id),
                "scope": {
                    "symbols": sorted(symbols),
                    "start": str(start),
                    "end_exclusive": str(end_exclusive),
                },
                "request_hash": ingestion_request_hash(
                    {
                        "feed_id": feed_id,
                        "symbols": sorted(symbols),
                        "start": str(start),
                        "end_exclusive": str(end_exclusive),
                        "eligibility": eligibility,
                        "revision_reason": revision_reason,
                        "authorization_scope": authorization_scope(settings, feed_id),
                    }
                ),
            },
        )
        try:
            from qrs.data.assets.feed_index import recover_publication

            with exclusive_lock(root / "merge.lock", wait=True):
                recover_publication(registry, feed_id)
            present = {symbol: set() for symbol in symbols}
            check_feed_access(settings, feed_id, "read", symbols=list(symbols))
            versions = publication_versions(registry, feed_id)
            if versions:
                row = feed_version(registry, feed_id, versions[0]["revision"])
                if row["audit_state"] != "passed":
                    raise ValueError("已有数据的审计或用途资格不足")
                receipt["revision"] = row["revision"]
                manifest = read_json(
                    root / "revisions" / row["revision"] / "manifest.json"
                )
                from qrs.data.assets.feed_batches import source_references

                for source in source_references(
                    settings,
                    manifest,
                    symbols=list(symbols),
                    start=pd.Timestamp(start, tz=definition.timezone).tz_convert("UTC"),
                    end=pd.Timestamp(end_exclusive, tz=definition.timezone).tz_convert(
                        "UTC"
                    ),
                ):
                    if "raw_path" in source:
                        raw = (settings.storage_root / source["raw_path"]).resolve()
                        if (
                            not raw.is_relative_to(settings.storage_root.resolve())
                            or sha256_file(raw) != source["sha256"]
                        ):
                            raise ValueError("采集原件与登记摘要不一致")
                for entry in manifest["partitions"]:
                    if not set(symbols).intersection(entry["symbols"]):
                        continue
                    if (
                        pd.Timestamp(entry["last"])
                        .tz_convert(definition.timezone)
                        .date()
                        < start
                        or pd.Timestamp(entry["start"])
                        .tz_convert(definition.timezone)
                        .date()
                        >= end_exclusive
                    ):
                        continue
                    frame = read_partition(
                        root,
                        entry,
                        lineage=bool(manifest.get("fact_batches")),
                        symbols=list(symbols),
                        start=pd.Timestamp(start, tz=definition.timezone).tz_convert(
                            "UTC"
                        ),
                        end=pd.Timestamp(
                            end_exclusive, tz=definition.timezone
                        ).tz_convert("UTC"),
                    )
                    if eligibility == "research":
                        from qrs.data.assets.feed_read import _validate_research_scope

                        local_days = frame.timestamp.dt.tz_convert(
                            definition.timezone
                        ).dt.date
                        selected = frame.loc[
                            frame.symbol.isin(symbols)
                            & local_days.ge(start)
                            & local_days.lt(end_exclusive)
                        ]
                        _validate_research_scope(
                            registry, manifest, selected, list(definition.key_columns)
                        )
                    for sym, group in frame.loc[frame.symbol.isin(symbols)].groupby(
                        "symbol"
                    ):
                        present[sym].update(
                            group.timestamp.dt.tz_convert(definition.timezone).dt.date
                        )
            for symbol in symbols:
                for needed, group in groupby(
                    days,
                    key=lambda day, sym=symbol: (
                        revision_reason is not None or day not in present[sym]
                    ),
                ):
                    if not needed:
                        continue
                    requested = list(group)
                    left, right = requested[0], requested[-1] + timedelta(days=1)
                    evidence = {
                        "symbol": symbol,
                        "start": str(left),
                        "end_exclusive": str(right),
                        "reason": revision_reason or "missing_sessions",
                        "status": "requested",
                    }
                    receipt["requests"].append(evidence)
                    write_json(receipt_path, receipt)
                    from qrs.data.assets.feed_merge import publication_preflight

                    with exclusive_lock(root / "merge.lock", wait=True):
                        publication_preflight(registry, feed_id, [symbol])
                    check_feed_access(settings, feed_id, "acquire", symbols=[symbol])
                    with acquisition_scope(settings, feed_id, [symbol]):
                        frame, source_ref = fetch(symbol, left, right)
                    check_feed_access(settings, feed_id, "acquire", symbols=[symbol])
                    if (
                        not source_ref
                        or set(frame.symbol) != {symbol}
                        or len(frame) != len(requested)
                        or set(
                            pd.to_datetime(frame.timestamp, utc=True)
                            .dt.tz_convert(definition.timezone)
                            .dt.date
                        )
                        != set(requested)
                    ):
                        raise ValueError(
                            f"上游未交付完整的声明范围：{symbol} {left} 至 {right}"
                        )
                    result = merge_feed(
                        settings,
                        feed_id,
                        frame,
                        definition.contract(),
                        registry=registry,
                        source_refs=[source_ref],
                        eligibility=eligibility,
                        missing_only=revision_reason is None,
                        accept_historical_revision=revision_reason is not None,
                        coverage_windows=[
                            {
                                "symbol": symbol,
                                "start": str(left),
                                "end_exclusive": str(right),
                            }
                        ],
                    )
                    receipt["revision"] = result["revision"]
                    evidence.update(
                        status="published",
                        revision=result["revision"],
                        source=source_ref,
                    )
                    write_json(receipt_path, receipt)
            receipt["state"] = "completed"
            store.record_run_success(
                run_id, receipt["revision"], covered_dates={str(day) for day in days}
            )
        except Exception as error:
            from qrs.data.quality.error_classifier import classify_data_error

            receipt.update(state="failed", error_type=type(error).__name__)
            failure = classify_data_error(error)
            store.record_run_failure(
                run_id,
                getattr(error, "code", failure.code),
                failure.summary,
                evidence_path=str(receipt_path.relative_to(settings.storage_root)),
                next_retry_at=None,
            )
            raise
        finally:
            write_json(receipt_path, receipt)
    return receipt
