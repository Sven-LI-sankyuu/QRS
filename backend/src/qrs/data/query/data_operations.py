"""把流水线、单次尝试、调度心跳和已发布版本投影为三种正交状态。

所有读取只使用 SQLite 索引与轻量元数据，不扫描历史采集目录；迁移单独由 CLI 执行。
看盘会话可传入已读取的事实，避免页面和首页重复核对相同市场。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.access import install_run_visibility
from qrs.data.assets.feed_evidence import read_operation
from qrs.data.assets.feeds import get_feed, pipeline_feed_id
from qrs.data.assets.index import DataIndex
from qrs.data.assets.market_watch import WatchMarket
from qrs.data.instruments.calendar import calendar_from
from qrs.data.pipelines.feed_schedule import schedule_window
from qrs.data.pipelines.market_watch import WatchCalendar
from qrs.data.pipelines.ops_store import ACTIVE_RUN, DataOpsStore
from qrs.data.pipelines.pipeline_catalog import default_pipelines


def data_run_display_state(run: dict) -> str:
    """分块获取主动结束显示待接续；已被新成功替代的记录保持归档状态。"""
    return (
        "incomplete"
        if run["state"] == "failed" and run["error_code"] == "ACQUISITION_INCOMPLETE"
        else run["state"]
    )


def _manual_group(run_id, dataset, source, code, metadata):
    """精确范围相同才归组。早期分片使用带内容摘要的标的和期间原件名。"""
    from pathlib import Path

    value = json.loads(metadata)
    scope = value.get("scope")
    if not scope:
        keys = []
        for ref in value.get("source_refs", []):
            digest = ref.get("sha256", "")
            stem = Path(ref.get("raw_path", "")).stem
            if len(digest) != 64 or not stem.endswith("-" + digest):
                return run_id
            keys.append(stem[:-65])
        if not keys or not all(keys):
            return run_id
        scope = sorted(keys)
    return hashlib.sha256(
        json.dumps([dataset, source, code, scope], sort_keys=True).encode()
    ).hexdigest()


def maintenance_issues(view):
    """体检和目录共享已启用范围的维护问题，不改写最近任务或资产资格。"""
    issues = set()
    for item in view["pipelines"]:
        if not item["enabled"]:
            continue
        feed = pipeline_feed_id(item["pipeline_id"], item["source_id"])
        if view["scheduler"]["status"] != "running":
            issues.add(("scheduler", "SCHEDULER_HEARTBEAT_STALE"))
        if item["freshness"] != "fresh":
            issues.add(
                (
                    feed,
                    "FEED_LAGGING"
                    if item["freshness"] == "lagging"
                    else "FEED_NEVER_PUBLISHED",
                )
            )
        for row in item["unresolved"]:
            issues.add((feed, row["error_code"] or "ACQUISITION_FAILED"))
        if (item["dependency_state"] or {}).get("state") == "failed":
            issues.add((feed, "FEED_DEPENDENCY_NOT_READY"))
    return issues


def _lag(calendar, published, target):
    """按来源的交易时段计算差距，全天数据才按自然日。"""
    if not published or not target:
        return None
    if published >= target:
        return 0
    if calendar in {"24/7", "per_record"}:
        return (pd.Timestamp(target) - pd.Timestamp(published)).days
    return len(
        calendar_from(calendar, published).sessions_in_range(
            pd.Timestamp(published) + pd.Timedelta(days=1), target
        )
    )


def _retry(row, target, window, now, enabled):
    """只有当前目标在下个例行窗口前仍会重试时才对外承诺。"""
    value = row["next_retry_at"]
    if (
        not enabled
        or not value
        or row["target_date"] != target
        or target != window["target_date"]
    ):
        return None
    at = datetime.fromisoformat(value)
    if at <= now or (
        window["next_run_at"] and at >= datetime.fromisoformat(window["next_run_at"])
    ):
        return None
    return value


class DataOperationsQuery:
    """统一输出当前流水线与有界历史，读取不初始化或补写数据库。"""

    def __init__(self, settings: Settings, registry: DataIndex) -> None:
        """复用既有研究索引连接入口。"""
        self.settings = settings
        self.registry = registry
        self.store = DataOpsStore(settings, initialize=False)

    @read_operation
    def pipelines(
        self,
        *,
        sessions: dict | None = None,
        pipeline_id: str | None = None,
        now: datetime | None = None,
        versions=None,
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
                visible = install_run_visibility(connection, self.settings)
                selection = " AND pipeline_id=?" if pipeline_id is not None else ""
                parameters = (pipeline_id,) if pipeline_id is not None else ()
                rows = connection.execute(
                    f"""
                    SELECT * FROM (SELECT *,ROW_NUMBER() OVER (
                        PARTITION BY pipeline_id,source_id,dataset_key
                        ORDER BY target_date DESC,
                            started_at DESC,run_id DESC
                    ) n FROM data_runs WHERE pipeline_id IS NOT NULL
                        {selection} AND {visible}
                    ) WHERE n=1
                """,
                    parameters,
                ).fetchall()
                latest = {
                    (row["pipeline_id"], row["source_id"], row["dataset_key"]): dict(
                        row
                    )
                    for row in rows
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
                            + (
                                " WHERE pipeline_id=?"
                                if pipeline_id is not None
                                else ""
                            ),
                            parameters,
                        )
                    }
        now = now or datetime.now(UTC)
        from qrs.data.pipelines.scheduler import scheduler_alive

        scheduler_running = scheduler_alive(heartbeat, now)
        scheduler = {
            "status": "running" if scheduler_running else "stopped",
            "heartbeat_at": heartbeat["heartbeat_at"] if heartbeat else None,
            "pid": heartbeat["pid"] if heartbeat else None,
        }
        if versions is None:
            from .data_feeds import DataFeedQuery

            selected_feeds = {
                pipeline_feed_id(item["pipeline_id"], item["source_id"], self.settings)
                for item in definitions
            }
            versions = [
                row
                for selected in sorted(selected_feeds)
                for row in DataFeedQuery(self.settings, self.registry).revisions(
                    feed_id=selected, coverage=True
                )
            ]
        feed_rows = [row for row in versions if row["audit_state"] == "passed"]
        feed_versions = {row["feed_id"]: row for row in feed_rows}
        unresolved = self.store.unresolved(pipeline_id)
        result = []
        for definition in definitions:
            pipeline_id = definition["pipeline_id"]
            feed_id = pipeline_feed_id(pipeline_id, definition["source_id"])
            version = feed_versions.get(feed_id)
            failures = [
                row
                for row in unresolved
                if (row["pipeline_id"], row["source_id"], row["dataset_key"])
                == (pipeline_id, definition["source_id"], definition["dataset_key"])
            ]
            feed_definition = get_feed(feed_id, self.settings)
            window = schedule_window(
                definition["schedule_rule"], feed_definition.scheduling_timezone, now
            )
            enabled = bool(configured and definition["enabled"])
            current = None
            if definition["kind"] == "feed" or pipeline_id == "benchmark":
                target = window["target_date"]
                published = (
                    (pd.Timestamp(version["end_exclusive"]) - pd.Timedelta(days=1))
                    .date()
                    .isoformat()
                    if version
                    else None
                )
                lag = _lag(feed_definition.calendar, published, target)
            else:
                from .market_watch import MarketWatchQuery

                current = (
                    sessions.get(pipeline_id)
                    if sessions is not None
                    else MarketWatchQuery(
                        self.settings, WatchMarket(pipeline_id), registry=self.registry
                    ).sessions(include_pipeline=False, now=now)
                )
                if current is None:
                    target = published = lag = None
                else:
                    target, published = (
                        current["target_session"],
                        current["last_published_session"],
                    )
                    lag = None if published is None else 0
                    if published and target and published < target:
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
            # 覆盖日期只说明行情可用性。失败是否已解除以写入时的核验为准。
            dependency = dependency_waits.get(pipeline_id)
            if dependency and dependency["target_date"] != target:
                dependency = None
            running = enabled and scheduler_running
            last = latest.get(
                (pipeline_id, definition["source_id"], definition["dataset_key"])
            )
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
            for failure in failures:
                failure["next_retry_at"] = _retry(
                    failure,
                    target,
                    window,
                    now,
                    running
                    and last is not None
                    and last["run_id"] == failure["run_id"],
                )
            if attempt and last:
                attempt["next_retry_at"] = _retry(
                    attempt, target, window, now, running and last["state"] == "failed"
                )
                if attempt["state"] == "superseded":
                    # 当前表显示已被替代，失败原因仍可从该次运行的历史记录查到。
                    attempt.update(error_code=None, error_summary=None)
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
                    "enabled": enabled,
                    "next_run_at": window["next_run_at"] if running else None,
                    "data_end_date": published,
                    "expected_session": target,
                    "lag_sessions": lag,
                    "freshness": "missing"
                    if published is None
                    else "lagging"
                    if lag or (current and current.get("missing_dates"))
                    else "fresh",
                    "published_revision": version["revision"] if version else None,
                    "scheduler_status": scheduler["status"],
                    "last_run": attempt,
                    "unresolved": failures,
                    "dependency_state": dependency,
                }
            )
        return {"scheduler": scheduler, "pipelines": result}

    @read_operation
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
        group_failures: bool = False,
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
        clauses, args = (
            [
                "qrs_run_visible(metadata_json,source_id,dataset_key,pipeline_id,published_revision)"
            ],
            [],
        )
        if recent_days is not None:
            from datetime import timedelta

            clauses.append("started_at>=?")
            args.append((datetime.now(UTC) - timedelta(days=recent_days)).isoformat())
        if active_only:
            clauses.append(ACTIVE_RUN)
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
        group = group_failures and manual_only and active_only
        with self.store.connect(readonly=True) as connection:
            install_run_visibility(connection, self.settings)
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
            source = "data_runs" + where
            if group:
                connection.create_function(
                    "failure_group", 5, _manual_group, deterministic=True
                )
                source = (
                    """(SELECT *,ROW_NUMBER() OVER (
                        PARTITION BY grp ORDER BY started_at DESC,run_id DESC
                    ) AS seq,
                    json_group_array(json_object(
                        'run_id',run_id,'evidence_path',evidence_path,
                        'started_at',started_at))
                    OVER (PARTITION BY grp) AS members
                    FROM (SELECT *,CASE WHEN state='failed'
                        AND error_code IS NOT NULL THEN
                    failure_group(run_id,dataset_key,source_id,error_code,metadata_json)
                    ELSE run_id END grp FROM """
                    + source
                    + ")) WHERE seq=1"
                )
            total = connection.execute(
                "SELECT COUNT(*) FROM " + source, args
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM "
                + source
                + f" ORDER BY {sort_by} {'DESC' if sort_desc else 'ASC'},"
                "run_id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item.pop("metadata_json")
            if group:
                item.pop("grp")
                item.pop("seq")
                item["members"] = json.loads(item["members"])
                if any(
                    (r["evidence_path"] or "").startswith("/") for r in item["members"]
                ):
                    raise ValueError("数据运行证据引用不能暴露宿主路径")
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

    def jobs(
        self,
        *,
        sessions: dict | None = None,
        now: datetime | None = None,
        pipeline_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """展示当前维护与最近手工获取分别投影且不返回已替代失败。"""
        view = self.pipelines(sessions=sessions, now=now, pipeline_id=pipeline_id)
        jobs = []
        for pipeline in view["pipelines"]:
            run = pipeline["last_run"]
            phase = (
                "running"
                if run and run["state"] == "running"
                else "failed"
                if run and run["state"] == "failed" and pipeline["unresolved"]
                else "idle"
                if pipeline["freshness"] == "fresh"
                else "waiting"
            )
            source, dataset = pipeline["dataset_key"].split(":", 1)
            failures = pipeline["unresolved"]
            dependency = pipeline["dependency_state"]
            jobs.append(
                {
                    "scheduler_status": pipeline["scheduler_status"],
                    "scheduler_started_at": view["scheduler"].get("heartbeat_at")
                    if pipeline["scheduler_status"] != "running"
                    else None,
                    "freshness": pipeline["freshness"],
                    "job_id": "maintenance:" + pipeline["pipeline_id"],
                    "kind": "maintenance",
                    "pipeline_id": pipeline["pipeline_id"],
                    "provider": pipeline["source_id"],
                    "enabled": pipeline["enabled"],
                    "failures": failures,
                    "dependency": dependency,
                    "next_run_at": pipeline["next_run_at"],
                    "label": pipeline["label"],
                    "source_id": source,
                    "dataset_id": dataset,
                    "revision": pipeline["published_revision"],
                    "dataset_key": {"source_id": source, "dataset_id": dataset},
                    "phase": "failed" if failures else phase,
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
        if pipeline_id is not None:
            return jobs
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
    if pipeline["unresolved"]:
        phase = "failed"
    elif phase == "ready" and pipeline["freshness"] != "fresh":
        phase = "waiting_for_data"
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
        and not pipeline["unresolved"]
        and phase == "ready"
        and pipeline["enabled"],
    }
