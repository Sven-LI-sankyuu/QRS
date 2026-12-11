"""把流水线、单次尝试、调度心跳和已发布版本投影为三种正交状态。

所有读取只使用 SQLite 索引与轻量元数据，不扫描历史采集目录；迁移单独由 CLI 执行。
看盘会话可传入已读取的事实，避免页面和首页重复核对相同市场。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.feeds import get_feed, pipeline_feed_id
from qrs.data.assets.index import DataIndex
from qrs.data.assets.market_watch import WatchMarket
from qrs.data.pipelines.feed_schedule import schedule_window
from qrs.data.pipelines.market_watch import WatchCalendar
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.pipelines.pipeline_catalog import default_pipelines
from qrs.data.pipelines.scheduler import pipeline_target


def data_run_display_state(run: dict) -> str:
    """分块获取主动结束显示待接续；已被新成功替代的记录保持归档状态。"""
    return (
        "incomplete"
        if run["state"] == "failed" and run["error_code"] == "ACQUISITION_INCOMPLETE"
        else run["state"]
    )


class DataOperationsQuery:
    """统一输出当前流水线与有界历史，读取不初始化或补写数据库。"""

    def __init__(self, settings: Settings, registry: DataIndex) -> None:
        """复用既有研究索引连接入口。"""
        self.settings = settings
        self.registry = registry
        self.store = DataOpsStore(settings, initialize=False)

    def pipelines(
        self, *, sessions: dict | None = None, pipeline_id: str | None = None
    ) -> dict[str, Any]:
        """按四项定义关联最新运行和调度心跳，保留无运行和缺数据事实。"""
        configured = self.store.pipelines()
        definitions = configured or default_pipelines(self.settings)
        if pipeline_id is not None:
            definitions = [
                item for item in definitions if item["pipeline_id"] == pipeline_id
            ]
        latest, heartbeat, dependency_waits = {}, None, {}
        if self.store.path.exists():
            with self.store.connect(readonly=True) as connection:
                rows = connection.execute("""
                    SELECT * FROM (SELECT *,ROW_NUMBER() OVER (
                        PARTITION BY pipeline_id,source_id ORDER BY target_date DESC,
                            started_at DESC,run_id DESC
                    ) n FROM data_runs WHERE pipeline_id IS NOT NULL) WHERE n=1
                """).fetchall()
                latest = {
                    (row["pipeline_id"], row["source_id"]): dict(row) for row in rows
                }
                row = connection.execute(
                    "SELECT * FROM scheduler_heartbeats WHERE scheduler_id='data'"
                ).fetchone()
                heartbeat = dict(row) if row else None
                if connection.execute(
                    "SELECT name FROM sqlite_master WHERE name='data_dependency_waits'"
                ).fetchone():
                    dependency_waits = {
                        row["pipeline_id"]: dict(row)
                        for row in connection.execute(
                            "SELECT * FROM data_dependency_waits"
                        )
                    }
        now = datetime.now(UTC)
        scheduler_running = bool(
            heartbeat
            and heartbeat["status"] == "running"
            and 0
            <= (now - datetime.fromisoformat(heartbeat["heartbeat_at"])).total_seconds()
            < 90
        )
        scheduler = {
            "status": "running" if scheduler_running else "stopped",
            "heartbeat_at": heartbeat["heartbeat_at"] if heartbeat else None,
            "pid": heartbeat["pid"] if heartbeat else None,
        }
        feed_rows = self.registry._rows(
            "SELECT feed_id,end_exclusive,revision FROM (SELECT *,ROW_NUMBER() OVER ("
            "PARTITION BY feed_id ORDER BY "
            "created_at DESC, revision DESC) n FROM feed_revisions "
            "WHERE storage_kind='partitioned') "
            "WHERE n=1 AND audit_state='passed'"
        )
        feed_versions = {row["feed_id"]: row for row in feed_rows}
        result = []
        for definition in definitions:
            pipeline_id = definition["pipeline_id"]
            feed_id = pipeline_feed_id(pipeline_id, definition["source_id"])
            version = feed_versions.get(feed_id)
            if definition["kind"] == "feed" or pipeline_id == "benchmark":
                target = pipeline_target(self.settings, pipeline_id)
                published = (
                    (pd.Timestamp(version["end_exclusive"]) - pd.Timedelta(days=1))
                    .date()
                    .isoformat()
                    if version
                    else None
                )
                lag = (
                    (pd.Timestamp(target) - pd.Timestamp(published)).days
                    if published
                    else None
                )
            else:
                from .market_watch import MarketWatchQuery

                current = (
                    sessions[pipeline_id]
                    if sessions is not None
                    else MarketWatchQuery(
                        self.settings, WatchMarket(pipeline_id), registry=self.registry
                    ).sessions(include_pipeline=False)
                )
                target, published = (
                    current["target_session"],
                    current["last_published_session"],
                )
                lag = None if published is None else 0
                if published and published < target:
                    calendar = WatchCalendar(
                        WatchMarket(pipeline_id),
                        self.settings,
                        first=(pd.Timestamp(published) - pd.Timedelta(days=1))
                        .date()
                        .isoformat(),
                    )
                    lag = sum(
                        day.date().isoformat() not in calendar.excluded
                        for day in calendar.calendar.sessions_in_range(
                            pd.Timestamp(published) + pd.Timedelta(days=1),
                            pd.Timestamp(target),
                        )
                    )
            feed_definition = get_feed(feed_id, self.settings)
            window = schedule_window(
                definition["schedule_rule"], feed_definition.scheduling_timezone, now
            )
            last = latest.get((pipeline_id, definition["source_id"]))
            attempt = (
                {
                    key: last[key]
                    for key in (
                        "run_id",
                        "state",
                        "source_id",
                        "target_date",
                        "error_code",
                        "error_summary",
                        "next_retry_at",
                        "started_at",
                        "finished_at",
                        "published_revision",
                    )
                }
                if last
                else None
            )
            if attempt and last:
                attempt["reused_bytes"] = json.loads(last["metadata_json"]).get(
                    "reused_bytes"
                )
            result.append(
                {
                    **{
                        key: definition[key]
                        for key in (
                            "pipeline_id",
                            "label",
                            "dataset_key",
                            "kind",
                            "calendar",
                            "source_id",
                            "schedule_rule",
                        )
                    },
                    "enabled": bool(configured and definition["enabled"]),
                    "next_run_at": window["next_run_at"]
                    if configured and definition["enabled"]
                    else None,
                    "data_end_date": published,
                    "expected_session": target,
                    "lag_sessions": lag,
                    "freshness": "missing"
                    if published is None
                    else "lagging"
                    if published < target
                    else "fresh",
                    "published_revision": version["revision"] if version else None,
                    "scheduler_status": scheduler["status"],
                    "last_run": attempt,
                    "dependency_state": dependency_waits.get(pipeline_id),
                }
            )
        return {"scheduler": scheduler, "pipelines": result}

    def runs(
        self,
        *,
        active_only: bool = True,
        offset: int = 0,
        limit: int = 50,
        pipeline_id: str | None = None,
        state: str | None = None,
        manual_only: bool = False,
        recent_days: int | None = None,
        q: str | None = None,
        sort_by: str = "started_at",
        sort_desc: bool = True,
    ) -> dict[str, Any]:
        """在数据库中筛选并分页；已替代失败只在显式历史视图中返回。"""
        if recent_days is not None and not 1 <= recent_days <= 3650:
            raise ValueError("近期天数必须位于1至3650")
        if offset < 0 or not 1 <= limit <= 200:
            raise ValueError("数据运行分页参数无效")
        selected_states = state.split(",") if state else []
        if set(selected_states) - {
            "running",
            "succeeded",
            "failed",
            "superseded",
            "incomplete",
        }:
            raise ValueError("数据运行状态无效")
        if sort_by not in {
            "started_at",
            "finished_at",
            "state",
            "dataset_key",
            "source_id",
        }:
            raise ValueError("数据运行排序字段无效")
        if not self.store.path.exists():
            return {
                "items": [],
                "total": 0,
                "offset": offset,
                "limit": limit,
                "facets": {"states": []},
            }
        clauses, args = [], []
        if recent_days is not None:
            from datetime import timedelta

            clauses.append("started_at>=?")
            args.append((datetime.now(UTC) - timedelta(days=recent_days)).isoformat())
        if active_only:
            clauses.append("state<>'superseded'")
        if pipeline_id is not None:
            clauses.append("pipeline_id=?")
            args.append(pipeline_id)
        if manual_only:
            clauses.append("trigger='manual' AND pipeline_id IS NULL")
        display_expression = (
            "CASE WHEN state='failed' AND error_code='ACQUISITION_INCOMPLETE' "
            "THEN 'incomplete' ELSE state END"
        )
        base_where = " WHERE " + " AND ".join(clauses) if clauses else ""
        base_args = tuple(args)
        if selected_states:
            clauses.append(
                display_expression
                + " IN ("
                + ",".join("?" for _ in selected_states)
                + ")"
            )
            args.extend(selected_states)
        if q:
            clauses.append(
                "instr(lower(dataset_key || ' ' || source_id || ' ' || "
                "COALESCE(error_summary,'')),lower(?))>0"
            )
            args.append(q)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.store.connect(readonly=True) as connection:
            facet_states = [
                row[0]
                for row in connection.execute(
                    "SELECT DISTINCT "
                    + display_expression
                    + " FROM data_runs"
                    + base_where,
                    base_args,
                )
            ]
            total = connection.execute(
                "SELECT COUNT(*) FROM data_runs" + where, args
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM data_runs"
                + where
                + f" ORDER BY {sort_by} {'DESC' if sort_desc else 'ASC'},"
                + "run_id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item.pop("metadata_json")
            item["display_state"] = data_run_display_state(item)
            # 证据必须为存储根下的相对引用，网页不返回宿主绝对路径。
            if item["evidence_path"] and item["evidence_path"].startswith("/"):
                raise ValueError("数据运行证据引用不能暴露宿主路径")
            items.append(item)
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "facets": {"states": sorted(facet_states)},
        }

    def jobs(self, *, sessions: dict | None = None) -> list[dict[str, Any]]:
        """展示当前维护与最近手工获取分别投影且不返回已替代失败。"""
        view = self.pipelines(sessions=sessions)
        jobs = []
        for pipeline in view["pipelines"]:
            run = pipeline["last_run"]
            phase = (
                "running"
                if run and run["state"] == "running"
                else "failed"
                if run and run["state"] == "failed"
                else "idle"
                if pipeline["freshness"] == "fresh"
                else "waiting"
            )
            source, dataset = pipeline["dataset_key"].split(":", 1)
            jobs.append(
                {
                    "job_id": "maintenance:" + pipeline["pipeline_id"],
                    "kind": "maintenance",
                    "label": pipeline["label"],
                    "source_id": source,
                    "dataset_id": dataset,
                    "revision": pipeline["published_revision"],
                    "dataset_key": {"source_id": source, "dataset_id": dataset},
                    "phase": phase,
                    "target_date": pipeline["expected_session"],
                    "last_published_date": pipeline["data_end_date"],
                    "progress": None,
                    "last_error": {
                        "at": run["finished_at"],
                        "message": run["error_summary"],
                    }
                    if run and run["state"] == "failed"
                    else None,
                    "heartbeat_at": view["scheduler"]["heartbeat_at"],
                    "updated_at": run["finished_at"] or run["started_at"]
                    if run
                    else None,
                }
            )
        for run in self.runs(limit=20, manual_only=True, recent_days=30)["items"]:
            source, dataset = run["dataset_key"].split(":", 1)
            jobs.append(
                {
                    "job_id": run["run_id"],
                    "kind": "acquisition",
                    "label": "手工采集",
                    "source_id": source,
                    "dataset_id": dataset,
                    "revision": run["published_revision"],
                    "dataset_key": {"source_id": source, "dataset_id": dataset},
                    "phase": {
                        "incomplete": "waiting",
                        "running": "running",
                        "succeeded": "idle",
                        "failed": "failed",
                    }[run["display_state"]],
                    "target_date": run["target_date"],
                    "last_published_date": None,
                    "progress": None,
                    "last_error": {
                        "at": run["finished_at"],
                        "message": run["error_summary"],
                    }
                    if run["state"] == "failed"
                    else None,
                    "heartbeat_at": None,
                    "updated_at": run["finished_at"] or run["started_at"],
                }
            )
        return jobs


def service_summary(pipeline: dict, scheduler: dict) -> dict | None:
    """按调度心跳及最新运行计算服务状态，缺心跳时明确保留无服务记录。"""
    if scheduler["heartbeat_at"] is None:
        return None
    run = pipeline["last_run"]
    phase = (
        {
            "running": "refreshing",
            "succeeded": "ready",
            "failed": "failed",
            "superseded": "ready",
        }[run["state"]]
        if run
        else "waiting_for_data"
    )
    return {
        "phase": phase,
        "phase_raw": phase,
        "state": phase,
        "freshness": "fresh" if scheduler["status"] == "running" else "stale",
        "updated_at": run["finished_at"] or run["started_at"]
        if run
        else scheduler["heartbeat_at"],
        "heartbeat_at": scheduler["heartbeat_at"],
        "last_attempt_at": run["started_at"] if run else None,
        "next_retry_at": run["next_retry_at"] if run else None,
        "last_failure": {
            "type": run["error_code"],
            "reason_code": None,
            "at": run["finished_at"],
        }
        if run and run["state"] == "failed"
        else None,
        "target_session": pipeline["expected_session"],
        "source_revision": pipeline["published_revision"],
        "healthy": pipeline["freshness"] == "fresh"
        and scheduler["status"] == "running"
        and bool(run and run["state"] == "succeeded"),
    }
