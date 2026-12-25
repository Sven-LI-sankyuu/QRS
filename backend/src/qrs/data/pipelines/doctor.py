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
from qrs.io import read_json, sha256_file
from qrs.storage.sqlite_index import readonly_rows

from .scheduler import validate_dependency_graph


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
        graph = validate_dependency_graph(settings=settings)
        dag = {"status": "passed", "edges": {k: list(v) for k, v in graph.items() if v}}
    except ValueError as error:
        dag = {"status": "failed", "reason": str(error)}
        issues.append({"code": "DEPENDENCY_GRAPH_INVALID", "summary": str(error)})
    try:
        versions = readonly_rows(
            registry,
            "SELECT * FROM (SELECT *,ROW_NUMBER() OVER (PARTITION BY feed_id "
            "ORDER BY created_at DESC, revision DESC) n "
            "FROM feed_revisions WHERE storage_kind='partitioned') WHERE n=1",
        )
        pipelines = readonly_rows(ops, "SELECT * FROM data_pipelines WHERE enabled=1")
        conflicts = readonly_rows(
            ops,
            "SELECT run_id,pipeline_id,dataset_key,started_at,evidence_path "
            "FROM data_runs WHERE state='failed' "
            "AND error_code='HISTORICAL_REVISION_CONFLICT'",
        )
    except sqlite3.DatabaseError as error:
        issues.append({"code": "SQLITE_INVALID", "summary": type(error).__name__})
        versions = []
        pipelines = []
    from qrs.data.assets.feeds import get_feed, pipeline_feed_id
    from qrs.data.assets.index import ReadonlyDataIndex
    from qrs.data.query.data_operations import DataOperationsQuery, maintenance_issues
    from qrs.data.query.market_watch import indexed_sessions

    sessions = {}
    verified = []
    heartbeat_ok = False
    heartbeat_at = None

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
                if (
                    manifest["revision"] != row["revision"]
                    or sha256_file(path) != row["manifest_sha256"]
                ):
                    raise ValueError("版本不一致")
                entry["status"] = "published"
                entry["symbol_freshness"] = manifest.get("symbol_freshness", {})
                entry["symbol_issues"] = {
                    key: value
                    for key, value in entry["symbol_freshness"].items()
                    if value["status"] != "current"
                }
                if row["audit_state"] != "passed":
                    entry["status"] = "needs_audit"
                    issues.append({"code": "AUDIT_REQUIRED", "feed_id": row["feed_id"]})
                else:
                    verified.append(row)
                if entry["enabled"] and row["audit_state"] == "passed":
                    pipeline = enabled[row["feed_id"]]
                    if pipeline["kind"] == "market_watch":
                        current = indexed_sessions(
                            settings, pipeline, row, manifest, clock
                        )
                        sessions[pipeline["pipeline_id"]] = current
                        entry["coverage"] = current["coverage"]
                        entry["missing_dates"] = current.get("missing_dates")
            except (
                ValueError,
                KeyError,
                OSError,
                TypeError,
                sqlite3.DatabaseError,
            ) as error:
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
    if pipelines:
        try:
            view = DataOperationsQuery(settings, ReadonlyDataIndex(settings)).pipelines(
                # 仅回放传入固定时钟，实时查询在读到最新心跳后取时。
                sessions=sessions,
                now=now,
                versions=verified,
            )
            heartbeat_ok = view["scheduler"]["status"] == "running"
            heartbeat_at = view["scheduler"]["heartbeat_at"]
            facts = {
                pipeline_feed_id(item["pipeline_id"], item["source_id"]): item
                for item in view["pipelines"]
                if item["enabled"]
            }
            for item in facts.values():
                dependency = item["dependency_state"]
                if dependency and dependency["state"] == "waiting_dependency":
                    waiting.append(dependency)
            for feed in feeds:
                item = facts.get(feed["feed_id"])
                if not item:
                    continue
                feed.update(
                    target_date=item["expected_session"],
                    actual_date=item["data_end_date"],
                    lag_sessions=item["lag_sessions"],
                    next_run_at=item["next_run_at"],
                    unresolved=[
                        {
                            k: r[k]
                            for k in (
                                "target_date",
                                "error_code",
                                "attempts",
                                "next_retry_at",
                            )
                        }
                        for r in item["unresolved"]
                    ],
                )
                if feed["actual_date"] and feed["target_date"]:
                    feed["lag_calendar_days"] = max(
                        0,
                        (
                            datetime.fromisoformat(feed["target_date"])
                            - datetime.fromisoformat(feed["actual_date"])
                        ).days,
                    )
            for feed_id, code in sorted(maintenance_issues(view)):
                if feed_id in known and code == "FEED_NEVER_PUBLISHED":
                    continue
                issues.append({"code": code, "feed_id": feed_id})
        except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as exc:
            issues.append(
                {"code": "MAINTENANCE_INVALID", "summary": type(exc).__name__}
            )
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
            "heartbeat_at": heartbeat_at,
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
