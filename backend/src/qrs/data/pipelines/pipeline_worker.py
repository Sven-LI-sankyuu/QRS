"""执行一条已冻结的数据运行，结果、错误证据和重试时刻均提交至运维账本。

本模块由调度器通过当前解释器及可选显式包装器启动；错误只结束本次运行，不影响其他流水线。
成功与连续故障通知通过统一发件箱产生边沿事件，不直接连接消息渠道。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import traceback
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qrs.config import Settings, get_settings
from qrs.data.quality.error_classifier import classify_data_error
from qrs.data.transport.provider_transport import (
    credentials,
    redact_provider_text,
    safe_error,
)
from qrs.data.transport.transport_policy import record_requests
from qrs.io import read_json, write_json
from qrs.notifications import NotificationEvent, emit_notification
from qrs.notifications.contracts import NotificationPayload
from qrs.notifications.store import NotificationStore
from qrs.storage.locking import exclusive_lock

from .ops_store import DataOpsStore
from .scheduler import retry_at


def execute_pipeline(settings: Settings, run_id: str) -> int:
    """在独立错误边界内执行，数据发布与通知写入的结果分别保留。"""
    store = DataOpsStore(settings)
    run = store.run(run_id)
    from .timing import measure_run

    try:
        with measure_run() as report:
            return _execute(settings, store, run_id, run)
    finally:
        report["worker_finished_at"] = datetime.now(UTC).isoformat()
        outcome = store.run(run_id)
        report["review_required"] = (
            outcome["error_code"] == "HISTORICAL_REVISION_CONFLICT"
        )
        if outcome["state"] == "succeeded" and outcome["published_revision"]:
            report["published_revision"] = outcome["published_revision"]
            report["verified_at"] = outcome["finished_at"]
        with store.connect() as db:
            db.execute(
                "UPDATE data_runs SET metadata_json=json_set("
                "metadata_json,'$.timing',json(?)) WHERE run_id=?",
                (json.dumps(report), run_id),
            )


def _execute(settings, store, run_id, run):
    """复用调度器的同一个运行身份。"""
    pipeline = json.loads(run["metadata_json"])["pipeline"]
    target = run["target_date"]
    root = settings.storage_root / "data_ops" / "runs" / run_id
    root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    prior = [
        item
        for item in store.unresolved(run["pipeline_id"], run["source_id"])
        if item["dataset_key"] == run["dataset_key"]
    ]
    transport = root / "requests.jsonl"
    try:
        from qrs.data.assets.access import acquisition_scope
        from qrs.data.assets.feeds import pipeline_feed_id

        from .feed_preparation import validate_parent_versions
        from .pipeline_catalog import feed_pipeline_config

        scope_config = (
            feed_pipeline_config(settings).get(run["pipeline_id"], {})
            if pipeline["kind"] == "feed"
            else {}
        )
        feed_id = pipeline_feed_id(run["pipeline_id"], run["source_id"], settings)
        if authorization := os.environ.get("QRS_DATA_APPROVED_PROXY_AUTH"):
            allowed = read_json(Path(authorization)).get("allowed_pipelines")
            if allowed is not None and run["pipeline_id"] not in allowed:
                raise PermissionError("下载授权未包含此流水线")
        with (
            acquisition_scope(settings, feed_id, []),
            record_requests(transport),
            exclusive_lock(
                settings.storage_root / "data_ops" / f"{run['pipeline_id']}.lock"
            ),
        ):
            pinned = json.loads(run["metadata_json"]).get("parent_versions", {})
            validate_parent_versions(settings, pipeline, target, pinned, scope_config)
            feed = None
            if pipeline["kind"] == "feed":
                from .feed_maintenance import refresh_feed
                from .pipeline_catalog import feed_pipeline_config

                feed_config = feed_pipeline_config(settings)[run["pipeline_id"]]
                if feed_config.get("prepare_command"):
                    from .feed_preparation import prepare_feed

                    feed = prepare_feed(
                        settings, pipeline, target, feed_config, pinned_parents=pinned
                    )
                else:
                    feed = refresh_feed(settings, run["pipeline_id"], target)
                revision = feed["feed_revision"]
            elif run["pipeline_id"] in {"benchmark", "cn", "us", "commodities"}:
                from .display_feeds import refresh_display_feed

                feed = refresh_display_feed(settings, pipeline, target, run_id)
                revision = feed["feed_revision"]
            else:
                raise ValueError("数据流水线来源尚未实现或未验收")
        validate_parent_versions(settings, pipeline, target, pinned, scope_config)
        if feed is None:
            raise ValueError("在线数据发布缺少唯一标准源版本")
        if feed:
            with store.connect() as connection:
                connection.execute(
                    "UPDATE data_runs SET metadata_json=json_set(metadata_json, "
                    "'$.feed_id', ?, '$.feed_revision', ?, "
                    "'$.reused_bytes', ?) WHERE run_id=?",
                    (
                        feed["feed_id"],
                        feed["feed_revision"],
                        feed.get("reused_bytes"),
                        run_id,
                    ),
                )
        covered = {target}
        if pipeline["kind"] == "market_watch":
            from qrs.data.assets.market_watch import WatchMarket

            from .display_feeds import (
                covered_sessions,
                display_frames,
                display_source,
                watch_sessions,
            )

            source = display_source(
                settings,
                run["dataset_key"].split(":", 1)[1],
                revision,
                source_id=run["source_id"],
                pipeline_id=run["pipeline_id"],
            )
            if source is None or source[1]["upstream_source_id"] != run["source_id"]:
                raise ValueError("看盘发布来源与请求不一致")
            directory, manifest = source
            covered = covered_sessions(
                display_frames(directory, manifest, settings),
                manifest["symbols"],
                run["source_id"],
            )
            covered = set(
                watch_sessions(covered, WatchMarket(pipeline["pipeline_id"]), settings)
            )
        if target not in covered:
            raise ValueError(f"FEED_MISSING_SESSIONS：{target} 未通过同源完整覆盖核验")
        store.record_run_success(
            run_id,
            revision,
            covered_dates=covered,
        )
    except Exception as error:
        message = safe_error(error, credentials(settings))
        failure = classify_data_error(error)
        source_evidence = getattr(error, "source_evidence", None)
        if source_evidence is not None:
            source_path = root / "source-error-evidence.json"
            write_json(source_path, source_evidence)
            error.evidence_path = source_path
        evidence = root / "failure.json"
        write_json(
            evidence,
            {
                "run_id": run_id,
                "error_type": type(error).__name__,
                "source_id": run["source_id"],
                "target_date": target,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
                "attempts": len(transport.read_text().splitlines())
                if transport.exists()
                else 0,
                "stage": "quality"
                if failure.code.startswith("AUDIT_")
                else "transport"
                if failure.code.startswith("UPSTREAM_")
                else "processing",
                "message": message,
                "error_code": failure.code,
                "error_summary": failure.summary,
                "source_evidence_path": str(path)
                if (path := getattr(error, "evidence_path", None)) is not None
                else None,
                "at": datetime.now(UTC).isoformat(),
            },
        )
        with store.connect(readonly=True) as connection:
            count = (
                connection.execute(
                    "SELECT COUNT(*) FROM data_runs WHERE pipeline_id=? "
                    "AND target_date=? "
                    "AND source_id=? "
                    "AND state='failed'",
                    (run["pipeline_id"], target, run["source_id"]),
                ).fetchone()[0]
                + 1
            )
        store.record_run_failure(
            run_id,
            failure.code,
            failure.summary,
            evidence_path=str(evidence.relative_to(settings.storage_root)),
            next_retry_at=_next_retry(pipeline, count) if failure.retryable else None,
        )
        if not failure.retryable or count == 3:
            emit_transition(
                settings,
                {**run, "error_code": failure.code},
                pipeline["label"],
                failure.summary,
                recovered=False,
                traceback_text=redact_provider_text(
                    traceback.format_exc(), credentials(settings)
                ),
            )
        return 1
    if (
        prior
        and target in covered
        and all(item["target_date"] in covered for item in prior)
    ):
        emit_transition(
            settings, run, pipeline["label"], "数据已发布至 " + target, recovered=True
        )
    return 0


def _next_retry(pipeline: dict, count: int) -> str | None:
    """按该次已冻结流水线的市场时区与调度规则计算退避。"""
    from qrs.data.assets.feeds import get_feed, pipeline_feed_id

    definition = get_feed(
        pipeline_feed_id(pipeline["pipeline_id"], pipeline["source_id"])
    )
    return retry_at(
        count,
        definition.scheduling_timezone,
        schedule_rule=pipeline["schedule_rule"],
    )


def emit_transition(
    settings: Settings,
    run: dict,
    label: str,
    summary: str,
    *,
    recovered: bool,
    traceback_text: str | None = None,
    now: datetime | None = None,
) -> None:
    """按来源、目标及错误类型冷却，恢复按本次核验去重，发送由现有通知内核独立完成。"""
    kind = "recovered" if recovered else "failed"
    now = now or datetime.now(UTC)
    raw_summary = summary
    lines = [line.strip() for line in summary.splitlines() if line.strip()]
    summary = (lines[-1] if lines else "数据任务未保存具体原因")[:180]
    identity = [
        run["pipeline_id"],
        run.get("source_id"),
        run.get("target_date"),
        run.get("error_code") or kind,
    ]
    if recovered:
        identity.append(run["run_id"])
    signature = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]
    bucket = int(now.timestamp()) // (12 * 3600)
    key = f"data:{run['pipeline_id']}:{bucket}:{kind}:{signature}"
    database = settings.storage_root / "notifications.db"
    if database.exists():
        with closing(
            NotificationStore(database, initialize=False).connect(readonly=True)
        ) as connection:
            if connection.execute(
                "SELECT 1 FROM events WHERE dedupe_key=? OR ("
                "category='health_alert' AND "
                "json_extract(payload_json,'$.payload.metadata.pipeline_id')=? AND "
                "json_extract(payload_json,'$.payload.metadata.error_signature')=? AND "
                "json_extract(payload_json,'$.payload.metadata.subtype')=? "
                "AND created_at>?) LIMIT 1",
                (
                    key,
                    run["pipeline_id"],
                    signature,
                    "recovery" if recovered else "fault",
                    (now - timedelta(hours=12)).astimezone(UTC).isoformat(),
                ),
            ).fetchone():
                return
    from qrs.notifications.settings import load_settings

    notification_config = load_settings(settings.config_root / "notifications")
    emit_notification(
        NotificationEvent(
            event_id="data:" + hashlib.sha256(key.encode()).hexdigest(),
            deployment_id=None,
            environment="platform",
            category="health_alert",
            severity="info" if recovered else "error",
            title=label + ("已恢复" if recovered else "维护失败"),
            dedupe_key=key,
            created_at=now,
            details_url=notification_config.link("data"),
            payload=NotificationPayload(
                summary=summary,
                metadata={
                    "pipeline_id": run["pipeline_id"],
                    "display_timezone": notification_config.display_timezone,
                    "run_id": run["run_id"],
                    "error_signature": signature,
                    "display_name": label,
                    "subtype": "recovery" if recovered else "fault",
                    "traceback": traceback_text
                    or (raw_summary if "\n" in raw_summary else None),
                },
            ),
        ),
        settings=settings,
    )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("用法：python -m qrs.data.pipelines.pipeline_worker RUN_ID")
    raise SystemExit(execute_pipeline(get_settings(), sys.argv[1]))
