"""协调完整观察批次的按日复用、获取、审计和原子发布。

供应商回调只交付一份完整表、原件引用和协议审计。本模块复用既有版本、
来源锁与运维账本，历史日期只能读取已有观察，禁止将现行目录倒填到过去。
"""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from qrs.data.assets.access import acquisition_scope, check_feed_access
from qrs.data.assets.feed_index import publication_versions
from qrs.data.assets.feed_merge import feed_root, merge_feed
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.index import DataIndex
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.transport.transport_policy import record_requests
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock


def _complete_batch(settings, definition, manifest, table, day):
    """完整批次凭据与实际行核对，首末日期或部分手工行均不代表已满足。"""
    from qrs.data.assets.feed_batches import source_references

    first = pd.Timestamp(day, tz=definition.timezone).tz_convert("UTC")
    last = first + pd.Timedelta(days=1)
    for ref in reversed(source_references(settings, manifest, start=first, end=last)):
        if "evidence_path" not in ref:
            continue
        with open_verified_dataset_file(
            settings.storage_root, ref["evidence_path"], ref["sha256"]
        ) as handle:
            audit = json.load(handle)
        if (
            not {
                "unique_records",
                "collection_started_at",
                "collection_finished_at",
                "observed_date",
            }
            <= audit.keys()
        ):
            continue
        reported = definition.time_basis == "report_date"
        if (audit.get("business_date") if reported else audit["observed_date"]) != day:
            continue
        if not reported and "collection_started_at" not in table:
            continue
        selected = (
            table
            if reported
            else table.loc[
                table.collection_started_at.eq(
                    pd.Timestamp(audit["collection_started_at"])
                )
            ]
        )
        if (
            len(selected) != audit["unique_records"]
            or selected.symbol.duplicated().any()
            or selected.available_at.max()
            > pd.Timestamp(audit["collection_finished_at"])
        ):
            continue
        return selected, audit
    return None


def collect_snapshot(settings, feed_id, session_date, fetch, *, refresh_reason=None):
    """复用完整观察；日期报告依合同取历史，现行目录只允许当天新取。"""
    day = date.fromisoformat(session_date)
    definition = get_feed(feed_id, settings)
    registry = DataIndex(settings)
    if definition.time_basis not in {"collection_interval", "report_date"}:
        raise ValueError("完整批次协调器要求明确的采集区间或报告日期合同")
    reported = definition.time_basis == "report_date"
    if refresh_reason is not None and not refresh_reason.strip():
        raise ValueError("快照刷新须说明原因")
    with exclusive_lock(feed_root(settings, feed_id) / "collect.lock", wait=True):
        prior_members = None
        for row in publication_versions(registry, feed_id):
            if not row["start"] <= session_date < row["end_exclusive"]:
                continue
            manifest = read_json(Path(row["path"]) / "manifest.json")
            table = read_feed_frame(
                registry,
                feed_id,
                row["revision"],
                symbols=manifest["symbols"],
                start=session_date,
                end_exclusive=str(day + timedelta(days=1)),
                fixed_membership=False,
                allow_missing_symbols=True,
            )
            complete = (
                _complete_batch(settings, definition, manifest, table, session_date)
                if not table.empty
                else None
            )
            if complete is not None:
                selected, audit = complete
                if refresh_reason:
                    prior_members = set(selected.symbol) if reported else None
                    break
                return dict(
                    feed_id=feed_id,
                    revision=row["revision"],
                    reused=True,
                    requests=0,
                    bytes=0,
                    http_attempts=0,
                    batch_started_at=audit["collection_started_at"],
                )
        began = datetime.now(UTC)
        today = began.astimezone(ZoneInfo(definition.timezone)).date()
        if (not reported and today != day) or day > today:
            raise ValueError("现行目录只允许获取当天观察，历史状态须有当时版本")
        run_id = "observation-" + uuid4().hex
        evidence = settings.storage_root / "data_ops/runs" / run_id
        evidence.mkdir(parents=True)
        store = DataOpsStore(settings)
        store.record_run_start(
            run_id,
            "feed:" + feed_id,
            pipeline_id=None,
            source_id=definition.provider,
            trigger="manual",
            target_date=session_date,
            metadata=dict(feed_id=feed_id, refresh_reason=refresh_reason),
        )
        try:
            http_log = evidence / "http.jsonl"
            with (
                acquisition_scope(settings, feed_id, [], all_symbols=True),
                record_requests(http_log),
            ):
                frame, sources, audit = fetch(began, evidence)
            finished = datetime.now(UTC)
            if finished.astimezone(ZoneInfo(definition.timezone)).date() != today:
                raise ValueError("完整观察跨越本地日期，禁止发布")
            if frame.empty or frame.symbol.duplicated().any() or not sources:
                raise ValueError("完整观察为空或证券代码重复")
            if reported:
                if "timestamp" not in frame or any(
                    pd.Timestamp(value).tzinfo is None for value in frame.timestamp
                ):
                    raise ValueError("日期报告须提供响应证明的带时区日期")
                dates = (
                    pd.to_datetime(frame.timestamp, utc=True)
                    .dt.tz_convert(definition.timezone)
                    .dt.date
                )
                if not dates.eq(day).all():
                    raise ValueError("报告实际日期与请求不符")
                if prior_members is not None and set(frame.symbol) != prior_members:
                    raise ValueError(
                        "同日报告修订的成员范围变化，现有合同禁止保留或推删记录"
                    )
                frame = frame.assign(available_at=pd.Timestamp(finished))
            else:
                frame = frame.assign(
                    timestamp=pd.Timestamp(began),
                    available_at=pd.Timestamp(finished),
                    collection_started_at=pd.Timestamp(began),
                    collection_finished_at=pd.Timestamp(finished),
                )
            check_feed_access(settings, feed_id, "acquire", all_symbols=True)
            audit_path = evidence / "audit.json"
            write_json(
                audit_path,
                dict(
                    **audit,
                    observed_date=today.isoformat(),
                    business_date=session_date if reported else None,
                    collection_started_at=began.isoformat(),
                    collection_finished_at=finished.isoformat(),
                    unique_records=len(frame),
                ),
            )
            result = merge_feed(
                settings,
                feed_id,
                frame,
                definition.contract(),
                eligibility="exploration",
                accept_historical_revision=reported and refresh_reason is not None,
                source_refs=[
                    *sources,
                    dict(
                        evidence_path=str(
                            audit_path.relative_to(settings.storage_root)
                        ),
                        sha256=sha256_file(audit_path),
                    ),
                ],
            )
            store.record_run_success(run_id, result["revision"])
            return dict(
                **result,
                collection_run_id=run_id,
                requests=len(sources),
                http_attempts=len(http_log.read_text().splitlines())
                if http_log.exists()
                else 0,
                bytes=sum(source["bytes"] for source in sources),
                reused=False,
            )
        except Exception as error:
            from qrs.data.quality.error_classifier import classify_data_error

            failure = evidence / "failure.json"
            write_json(
                failure, dict(error_type=type(error).__name__, message=str(error))
            )
            classified = classify_data_error(error)
            store.record_run_failure(
                run_id,
                getattr(error, "code", classified.code),
                classified.summary,
                evidence_path=str(failure.relative_to(settings.storage_root)),
                next_retry_at=None,
            )
            raise
