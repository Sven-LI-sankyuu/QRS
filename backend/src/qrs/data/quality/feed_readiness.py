"""把一次定时准备的完成水位投影为有效期，明确区分调度周期与进程心跳。"""

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from qrs.config import Settings
from qrs.data.assets.feeds import get_feed
from qrs.data.pipelines.feed_schedule import schedule_window
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.pipelines.pipeline_catalog import feed_pipeline_config


def scheduled_input_projection(
    settings: Settings,
    pipeline_id: str,
    source: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """保留原发布身份和真实完成时刻，只有当前目标已成功才允许使用到下次窗口。"""
    now = now or datetime.now(UTC)
    definition = get_feed(pipeline_id, settings)
    config = feed_pipeline_config(settings)[pipeline_id]
    window = schedule_window(config["schedule"], definition.scheduling_timezone, now)
    store = DataOpsStore(settings, initialize=False)
    latest = (
        store.latest(pipeline_id, definition.provider) if store.path.exists() else None
    )
    state = "missing"
    reason = "定时盘前准备尚无已完成记录"
    if latest:
        state = (
            "healthy"
            if source.get("state") == "healthy"
            and latest["state"] == "succeeded"
            and latest["target_date"] == window["target_date"]
            else "preparing_next_session"
            if latest["state"] == "running"
            else "failed"
        )
        reason = latest["error_summary"] or "定时准备尚未覆盖当前窗口"
        metadata = json.loads(latest["metadata_json"])
        if state == "healthy":
            with sqlite3.connect(
                f"file:{settings.registry_path}?mode=ro", uri=True
            ) as connection:
                audited = connection.execute(
                    "SELECT audit_state FROM feed_revisions "
                    "WHERE feed_id=? AND revision=?",
                    (pipeline_id, metadata.get("feed_revision")),
                ).fetchone()
            if not audited or audited[0] != "passed":
                state, reason = "failed", "准备成功记录缺少已审计标准源版本"
    return {
        **source,
        "state": state,
        "update_mode": "scheduled",
        "pipeline_id": pipeline_id,
        "target_date": latest["target_date"] if latest else None,
        "expected_target_date": window["target_date"],
        "valid_until": window["next_run_at"] if state == "healthy" else None,
        "message": None if state == "healthy" else reason,
    }
