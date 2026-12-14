"""只读检查数据索引、调度心跳、供应商凭据与历史冲突，默认不访问网络。

诊断使用 SQLite 聚合与每源一份清单，避免递归扫描分区；在线模式只执行
白名单 HTTPS HEAD 探测，异常仅保留类型，禁止把含认证信息的错误原文输出。
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from qrs.config import Settings
from qrs.data.query.access import access_guide
from qrs.data.transport.transport_policy import (
    DEFAULTS,
    build_http_session,
    resolve_transport_policy,
)
from qrs.io import read_json

from .scheduler import validate_dependency_graph


def _rows(path: Path, query: str, parameters=()) -> list[dict]:
    """仅打开已存在数据库，连接立即关闭，不初始化表或修复索引。"""
    if not path.exists():
        return []
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(query, parameters)]


def data_doctor(
    settings: Settings, *, online: bool = False, now: datetime | None = None
) -> dict:
    """返回结构化诊断与真实异常，空工作区同样可诊断且不创造事实。"""
    started = time.monotonic()
    clock = now or datetime.now(UTC)
    registry = settings.registry_path
    ops = settings.storage_root / "data_ops.db"
    issues = []
    feeds = []
    pipelines = []
    waiting = []
    conflicts = []
    try:
        graph = validate_dependency_graph()
        dag = {"status": "passed", "edges": {k: list(v) for k, v in graph.items() if v}}
    except ValueError as error:
        dag = {"status": "failed", "reason": str(error)}
        issues.append({"code": "DEPENDENCY_GRAPH_INVALID", "summary": str(error)})
    try:
        versions = _rows(
            registry,
            "SELECT * FROM (SELECT *,ROW_NUMBER() OVER (PARTITION BY feed_id "
            "ORDER BY created_at DESC) n "
            "FROM feed_revisions WHERE storage_kind='partitioned') WHERE n=1",
        )
        pipelines = _rows(ops, "SELECT * FROM data_pipelines WHERE enabled=1")
        heartbeats = _rows(
            ops, "SELECT * FROM scheduler_heartbeats WHERE scheduler_id=?", ("data",)
        )
        tables = _rows(
            ops,
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='data_dependency_waits'",
        )
        if tables:
            waiting = _rows(
                ops,
                "SELECT * FROM data_dependency_waits WHERE state='waiting_dependency'",
            )
        conflicts = _rows(
            ops,
            "SELECT run_id,pipeline_id,dataset_key,started_at,evidence_path "
            "FROM data_runs WHERE state='failed' "
            "AND error_code='HISTORICAL_REVISION_CONFLICT'",
        )
    except sqlite3.DatabaseError as error:
        issues.append({"code": "SQLITE_INVALID", "summary": type(error).__name__})
        versions = []
        heartbeats = []
    from qrs.data.assets.feeds import get_feed, pipeline_feed_id

    from .feed_schedule import schedule_window

    enabled = {pipeline_feed_id(p["pipeline_id"], p["source_id"]): p for p in pipelines}
    for row in versions:
        entry = {
            k: row[k]
            for k in (
                "feed_id",
                "revision",
                "end_exclusive",
                "audit_state",
                "eligibility",
            )
        }
        entry["enabled"] = row["feed_id"] in enabled
        path = Path(row["path"]) / "manifest.json"
        if not path.is_file():
            entry["status"] = "missing_manifest"
            issues.append({"code": "INDEX_STORAGE_MISMATCH", "feed_id": row["feed_id"]})
        else:
            try:
                manifest = read_json(path)
                if manifest["revision"] != row["revision"]:
                    raise ValueError("版本不一致")
                entry["status"] = "published"
                entry["symbol_freshness"] = manifest.get("symbol_freshness", {})
                entry["symbol_issues"] = {
                    key: value
                    for key, value in entry["symbol_freshness"].items()
                    if value["status"] != "current"
                }
                if entry["enabled"]:
                    definition = get_feed(row["feed_id"])
                    pipeline = enabled[row["feed_id"]]
                    target = schedule_window(
                        pipeline["schedule_rule"], definition.scheduling_timezone, clock
                    )["target_date"]
                    entry["target_date"] = target
                    actual = (
                        __import__("datetime").date.fromisoformat(row["end_exclusive"])
                        - __import__("datetime").timedelta(days=1)
                    ).isoformat()
                    entry["actual_date"] = actual
                    if target:
                        entry["lag_calendar_days"] = max(
                            0,
                            (
                                __import__("datetime").date.fromisoformat(target)
                                - __import__("datetime").date.fromisoformat(actual)
                            ).days,
                        )
                        if (
                            definition.calendar not in {"24/7", "per_record"}
                            and actual < target
                        ):
                            import exchange_calendars as xcals
                            import pandas as pd

                            cal = xcals.get_calendar(
                                definition.calendar, start=actual, end=target
                            )
                            entry["lag_sessions"] = len(
                                cal.sessions_in_range(
                                    pd.Timestamp(actual) + pd.Timedelta(days=1), target
                                )
                            )
                        else:
                            entry["lag_sessions"] = entry["lag_calendar_days"]
            except (ValueError, KeyError, OSError) as error:
                entry["status"] = "invalid_manifest"
                issues.append(
                    {
                        "code": "MANIFEST_INVALID",
                        "feed_id": row["feed_id"],
                        "error_type": type(error).__name__,
                    }
                )
        feeds.append(entry)
    known = {row["feed_id"] for row in versions}
    for feed_id in sorted(set(enabled) - known):
        feeds.append({"feed_id": feed_id, "enabled": True, "status": "never_published"})
        issues.append({"code": "FEED_NEVER_PUBLISHED", "feed_id": feed_id})
    heartbeat = heartbeats[0] if heartbeats else None
    heartbeat_ok = bool(
        heartbeat
        and heartbeat["status"] == "running"
        and 0
        <= (clock - datetime.fromisoformat(heartbeat["heartbeat_at"])).total_seconds()
        < 90
    )
    if pipelines and not heartbeat_ok:
        issues.append({"code": "SCHEDULER_HEARTBEAT_STALE"})
    if conflicts:
        issues.append(
            {"code": "UNRESOLVED_HISTORICAL_REVISION_CONFLICT", "count": len(conflicts)}
        )
    guide = access_guide(settings)
    assert guide.checks is not None
    secret_status = {
        key: "missing" if key in guide.checks[item.purpose].missing else "configured"
        for item in guide.catalog
        if item.channel == "dotenv"
        for key in item.keys
        if key != "ALPACA_API_ENDPOINT"
    }
    probes = []
    from qrs.data.transport.proxy_registry import network_status

    proxies = network_status(settings, probe=online)
    if proxies["status"] == "invalid_configuration":
        issues.append({"code": "PROXY_CONFIGURATION_INVALID"})
    if online:
        for provider in sorted(
            {get_feed(key).provider for key in enabled} & set(DEFAULTS)
        ):
            begin = time.monotonic()
            probe = {"provider": provider, "mode": "unresolved"}
            try:
                policy = resolve_transport_policy(provider, settings)
                probe["mode"] = policy.mode
                with build_http_session(provider, settings) as session:
                    response = session.head(
                        "https://" + policy.allowed_domains[0] + "/",
                        timeout=(3, 5),
                        allow_redirects=False,
                    )
                    probe["http_status"] = response.status_code
            except requests_error_types() as error:
                probe["error_type"] = type(error).__name__
            probe["elapsed_s"] = round(time.monotonic() - begin, 3)
            probes.append(probe)
    return {
        "status": "attention_required" if issues else "ok",
        "storage_root": str(settings.storage_root),
        "registry_exists": registry.is_file(),
        "credentials": secret_status,
        "access": guide.model_dump(mode="json", exclude_none=True),
        "scheduler": {
            "healthy": heartbeat_ok,
            "heartbeat_at": heartbeat["heartbeat_at"] if heartbeat else None,
        },
        "dependency_graph": dag,
        "waiting_dependencies": [
            {**row, "missing": json.loads(row.pop("missing_json"))} for row in waiting
        ],
        "feeds": feeds,
        "unresolved_conflicts": conflicts,
        "issues": issues,
        "online_probes": probes,
        "network_proxies": proxies,
        "elapsed_s": round(time.monotonic() - started, 3),
    }


def requests_error_types():
    """集中定义在线诊断可呈现的网络与配置异常，不吞掉程序错误。"""
    import requests

    return (requests.RequestException, ValueError, PermissionError, OSError)
