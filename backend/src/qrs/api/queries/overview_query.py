"""聚合首页轻量事实，复用部署状态、实验索引及数据维护的唯一投影。

实验只读取有界列表索引；看盘与作业共用一次会话读取，避免重复扫描和初始化。
所有告警保留来源和详情入口，缺失结果不参与收益或健康推断。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from threading import Lock
from time import perf_counter
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from qrs.api.queries.alerts import (
    data_records,
    delivery_alerts,
    deployment_alerts,
    project,
    service_alerts,
)
from qrs.api.queries.overview_models import (
    OverviewExperiment,
    OverviewSummary,
    RecentExperimentSummary,
)
from qrs.data.assets.feed_evidence import read_projection
from qrs.data.assets.market_watch import WatchMarket
from qrs.data.query.data_operations import DataOperationsQuery
from qrs.data.query.market_watch import MarketWatchQuery
from qrs.experiment.definition.index import EXPERIMENT_LIST_VERSION
from qrs.factor.definition.registry import list_factors
from qrs.io import file_identity


def _brief(text: str) -> str:
    """只取定义首段用于列表，完整解释保留在所属详情页。"""
    return text.strip().split("\n\n", 1)[0][:100]


def experiment_preview(row: dict[str, Any]) -> dict[str, Any]:
    """使用目录选中的同一方案，保留缺失及非代表性方案提示。"""
    chosen = row.get("representative_variant") or row.get("browser_variant")
    metrics = (chosen or {}).get("metrics") or {}
    engine = row.get("selected_engine") or "—"
    symbols = row.get("symbols", [])
    scope = (
        " / ".join(symbols)
        if row.get("symbol_count") and row["symbol_count"] <= len(symbols)
        else f"{row['symbol_count']} 标的"
        if row.get("symbol_count") is not None
        else "范围未记录"
    )
    notes = list(row.get("compatibility_warnings", []))
    if row.get("research_preview_error"):
        notes.append(row["research_preview_error"])
    if row.get("integrity_error"):
        notes.append(row["integrity_error"])
    if row.get("selection_status") in {"browser_default", "manual_required"}:
        notes.append("展示浏览方案，尚未选定代表方案")
    return {
        **{key: row[key] for key in RecentExperimentSummary.model_fields},
        "hypothesis": _brief(row["hypothesis"]),
        "engine": engine,
        "scope": scope,
        **{
            key: metrics.get(key)
            for key in ("total_return", "max_ddpercent", "sharpe_ratio")
        },
        "research_targets": row.get("research_targets", []),
        "research_preview": sorted(
            row.get("research_preview", []), key=lambda m: m["metric"] != "mean_rank_ic"
        )[:1],
        "trend": row.get("trend", []),
        "trend_horizon": row.get("trend_horizon"),
        "guide_example": "guide-example" in row.get("tags", [])
        and row.get("integrity_status") == "ok"
        and bool(chosen and chosen.get("result_run_id")),
        "result_note": "；".join(notes) or None,
    }


def focus_rows(experiments):
    """各领域已按登记时间和编号倒序，先各留一条，再用最新记录补至三条。"""
    ordered = sorted(
        [
            (item["created_at"], item["experiment_id"], mode)
            for mode, items in experiments.items()
            for item in items[1:]
        ],
        reverse=True,
    )
    remaining = 3 - sum(bool(items) for items in experiments.values())
    extra = Counter(mode for _, _, mode in ordered[:remaining])
    return {mode: items[: 1 + extra[mode]] for mode, items in experiments.items()}


READ_ERRORS = (OSError, ValueError, sqlite3.DatabaseError)


def _failure(errors, area, exc):
    """诊断保留在本地，网页只标出受损区域及错误类别。"""
    logging.getLogger(__name__).warning("概览读取失败 %s", area, exc_info=True)
    errors[area] = f"读取失败（{type(exc).__name__}）"


def _failure_identity(rows, previous, resolved):
    """只追溯同原因、相邻且曾同时未结的日期。扩展范围或结清后复发均更新批次。"""
    start, end = rows[0]["target_date"], rows[-1]["target_date"]
    joined = max(row["first_at"] for row in rows)
    if not resolved:
        return end, joined
    neighbors = {
        item["target_date"]: item["first_at"]
        for item in resolved
        if item["error_code"] == rows[-1]["error_code"]
        and item["resolved_at"] >= joined
    }
    following = {earlier: later for later, earlier in previous.items()}
    while previous.get(start) in neighbors:
        start = previous[start]
        joined = max(joined, neighbors[start])
    while following.get(end) in neighbors:
        end = following[end]
        joined = max(joined, neighbors[end])
    return end, joined


def _data_alerts(jobs, sessions, store=None):
    """用数据源、目录、目标日三者共同证明维护失败和看盘缺口的关联。"""
    result = []
    linked = set()
    for job in jobs:
        if job.get("kind") != "maintenance" or not job["enabled"]:
            continue
        pipeline = job["pipeline_id"]
        session = sessions.get(pipeline)
        path = "/data?pipeline=" + quote(pipeline, safe="")
        dependency = job.get("dependency")
        if dependency and dependency["state"] == "waiting_dependency":
            result.append(
                dict(
                    source="dependency:" + pipeline,
                    scope=dependency["target_date"],
                    episode=dependency.get("waiting_since"),
                    severity="warning",
                    title=job["label"],
                    detail=dependency["target_date"]
                    + " 等待上游数据："
                    + ", ".join(json.loads(dependency["missing_json"])),
                    target_path=path,
                )
            )
        groups = {}
        for row in job["failures"]:
            day = row["target_date"]
            matched = bool(
                session
                and session.get("source_id") == row["source_id"]
                and session.get("dataset_id") == job["dataset_id"]
                and day
                and "covered_dates" in session
                and day not in session["covered_dates"]
                and session.get("target_session")
                and day <= session["target_session"]
            )
            if matched:
                linked.add((pipeline, day))
            reason = row["error_code"]
            scope = (row["source_id"], job["dataset_id"], reason)
            if not matched or not reason:
                scope += (day,)
            groups.setdefault((scope, matched), []).append(row)
        resolved = None
        for (scope, matched), failures in groups.items():
            if matched and store is not None and resolved is None:
                resolved = store.resolved_failures_since(
                    pipeline,
                    failures[0]["source_id"],
                    failures[0]["dataset_key"],
                    min(row["first_at"] for row in job["failures"]),
                )
            ranges = []
            previous = None
            for row in failures:
                day = row["target_date"]
                if (
                    not ranges
                    or not matched
                    or session.get("previous_dates", {}).get(day) != previous
                ):
                    ranges.append([])
                ranges[-1].append(row)
                previous = day
            for rows in ranges:
                last = rows[-1]
                anchor, episode = _failure_identity(
                    rows,
                    session.get("previous_dates", {}) if matched else {},
                    resolved if matched and last["error_code"] else (),
                )
                dates = "、".join(str(r["target_date"]) for r in rows)
                detail = (
                    last["source_id"] + " · " + (last["error_summary"] or "原因未记录")
                )
                detail += " · " + "，".join(
                    f"{r['target_date']} 失败 {r['attempts']} 次" for r in rows
                )
                if matched:
                    detail += (
                        f" · 最近发布 {session['last_published_session'] or '缺失'}"
                    )
                retry = last["next_retry_at"]
                next_at = retry or job["next_run_at"]
                if next_at:
                    at = datetime.fromisoformat(next_at).astimezone(
                        ZoneInfo("Asia/Shanghai")
                    )
                    detail += (
                        (" · 下次重试 " if retry else " · 下次调度 ")
                        + at.strftime("%m-%d %H:%M")
                        + "（北京）"
                    )
                result.append(
                    dict(
                        severity="error",
                        source="data_job:" + job["job_id"],
                        scope=[*scope[:3], anchor],
                        episode=episode,
                        members=sorted(str(r["target_date"]) for r in rows),
                        started_at=min(r["first_at"] for r in rows),
                        checked_at=last.get("finished_at"),
                        code=last["error_code"],
                        title=job["label"]
                        + (f"缺 {dates} 行情" if matched else f" · {dates} 维护失败"),
                        detail=detail,
                        target_path=path,
                        related_path="/market-watch?market=" + pipeline
                        if matched
                        else None,
                    )
                )
    labels = {"cn": "A 股", "us": "美股", "commodities": "大宗商品"}
    disabled = {
        job["pipeline_id"]
        for job in jobs
        if job.get("kind") == "maintenance" and not job["enabled"]
    }
    for market, row in sessions.items():
        if market in disabled:
            continue
        gaps = [
            day
            for day in row.get("missing_dates", [row["target_session"]])
            if day and (market, day) not in linked
        ]
        if row["lagging"] and gaps:
            result.append(
                dict(
                    severity="warning",
                    source="market_watch:" + market,
                    title=labels[market] + "看盘滞后",
                    detail=f"最近发布 {row['last_published_session'] or '缺失'}，"
                    f"缺少 {'、'.join(gaps)}",
                    scope=[row.get("source_id"), row.get("dataset_id")],
                    episode=gaps[0],
                    members=gaps,
                    target_path="/market-watch?market=" + market,
                )
            )
    return result


class OverviewQuery:
    """组合现有只读查询，提供首页一次请求所需全部摘要。"""

    # 同时打开多个页面时只构建一次研究索引，实时账户与行情读取不持锁。
    _index_lock = Lock()

    def deployment_status(self, identity):
        """单独核对一个可见部署，无需运行全站概览。"""
        state = self.deployment_query.status(identity)
        item = dict(deployment_id=identity, name=state["name"], status=state)
        rows = deployment_alerts(self.settings, item)
        try:
            rows.extend(delivery_alerts(self.settings, identity))
        except READ_ERRORS:
            rows.append(
                dict(
                    source="notification:" + identity,
                    severity="warning",
                    title="投递记录",
                    detail="复核记录不可读",
                    condition="unverified",
                    target_path="/deployments/" + quote(identity, safe=""),
                )
            )
        return dict(state, alerts=project(self.settings, rows))

    @read_projection
    def data_alerts(self, market=None):
        """数据与看盘只读本领域，按已选市场裁剪相关证据。"""
        now = datetime.now(UTC)
        sessions = {}
        for name in WatchMarket:
            if market and market != name:
                continue
            try:
                sessions[name] = MarketWatchQuery(
                    self.settings, name, registry=self.registry
                ).sessions(include_pipeline=False, now=now)
            except READ_ERRORS:
                sessions[name] = dict(
                    lagging=False,
                    target_session=None,
                    last_published_session=None,
                    unverified=True,
                )
        operations = DataOperationsQuery(self.settings, self.registry)
        jobs = operations.jobs(sessions=sessions, pipeline_id=market)
        rows = _data_alerts(jobs, sessions, operations.store)
        from qrs.data.query.data_status import asset_health

        assets = [] if market else asset_health(self.settings)[2]
        rows.extend(data_records(operations.store, jobs, sessions, assets))
        if market:
            rows = [
                r
                for r in rows
                if r.get("related_path") == "/market-watch?market=" + market
                or r["target_path"]
                in {"/market-watch?market=" + market, "/data?pipeline=" + market}
            ]
        return project(self.settings, rows)

    @read_projection
    def overview(
        self, recent_limit: int = 8, *, local: bool = True, summary_only: bool = False
    ) -> dict[str, Any]:
        """严格读取真实索引与发布事实，不加载实验详情和行情明细。"""
        if not 1 <= recent_limit <= 20:
            raise ValueError("recent_limit 必须位于 1 到 20")
        from qrs.ops.query import ops_alerts

        now = datetime.now(UTC)
        started = perf_counter()
        times = {}

        def mark(stage):
            """同一请求按墙钟记录各读取阶段。"""
            nonlocal started
            end = perf_counter()
            times[stage] = round((end - started) * 1000, 1)
            started = end

        operational = local and not summary_only
        errors = {}
        try:
            alerts = ops_alerts(self.settings) if operational else []
        except READ_ERRORS as exc:
            _failure(errors, "服务", exc)
            alerts = []
        mark("ops")
        deployments = []
        registered = []
        try:
            if operational:
                deployments = self.deployment_query.summaries(errors=errors)
                registered = deployments
            else:
                # 只计登记。受限公开样本由 public_view 单独投影。
                registered = [
                    dict(strategy_id=item.strategy_id, environment=item.environment)
                    for item in self.deployment_query.history.registry.all()
                ]
        except READ_ERRORS as exc:
            _failure(errors, "部署", exc)
            deployments = []
        mark("deployments")
        coverage, updated, assets = None, None, []
        if operational:
            from qrs.data.query.data_status import asset_health

            try:
                coverage, updated, assets = asset_health(self.settings)
            except (*READ_ERRORS, KeyError, TypeError) as exc:
                _failure(errors, "数据覆盖", exc)
        mark("coverage")
        sessions = {}
        for market in WatchMarket if operational else ():
            try:
                sessions[market] = MarketWatchQuery(
                    self.settings, market, registry=self.registry
                ).sessions(include_pipeline=False, now=now)
            except READ_ERRORS as exc:
                _failure(errors, "看盘/" + market.value, exc)
        mark("markets")
        jobs = []
        data_alerts = []
        if operational:
            try:
                operations = DataOperationsQuery(self.settings, self.registry)
                jobs = operations.jobs(sessions=sessions)
                data_alerts = _data_alerts(jobs, sessions, operations.store)
                data_alerts.extend(
                    data_records(operations.store, jobs, sessions, assets)
                )
            except READ_ERRORS as exc:
                _failure(errors, "作业", exc)
                data_alerts = _data_alerts(jobs, sessions)
        mark("jobs")
        try:
            (
                strategies,
                definitions,
                factor_progress,
                experiments,
                recent_experiments,
                experiment_counts,
                dataset_counts,
            ) = self._overview_index(recent_limit)
        except (*READ_ERRORS, KeyError, TypeError) as exc:
            _failure(errors, "研究索引", exc)
            (
                strategies,
                definitions,
                factor_progress,
                experiments,
                recent_experiments,
                experiment_counts,
                dataset_counts,
            ) = (
                [],
                [],
                {},
                dict(backtest=[], research=[]),
                [],
                {},
                dict(versions=None, datasets=None, audited=None),
            )
        mark("index")
        deployment_counts = Counter(item["strategy_id"] for item in registered)
        recent_jobs = sorted(
            jobs,
            key=lambda item: (item["updated_at"] or "", item["job_id"]),
            reverse=True,
        )[:20]
        markets = [
            {
                "market": market.value,
                **{
                    key: row[key]
                    for key in ("last_published_session", "target_session", "lagging")
                },
            }
            for market, row in sessions.items()
        ]
        affected = set()
        children = []
        deployment_rows = []
        for item in deployments:
            state = item["status"]
            issues = state["health"]["active_issues"]
            if state.get("summary_error"):
                errors["账户摘要/" + item["deployment_id"]] = state["summary_error"]
            if issues:
                affected.add(item["deployment_id"])
            children.extend(deployment_alerts(self.settings, item))
            deployment_rows.append(
                {
                    **{
                        key: item[key]
                        for key in (
                            "deployment_id",
                            "name",
                            "environment",
                            "strategy_id",
                            "strategy_name",
                            "lifecycle",
                            "latest_equity",
                            "change_percent",
                            "return_verified",
                            "return_session_date",
                            "currency",
                            "latest_fact_at",
                        )
                    },
                    "execution_gate": state["execution_gate"]["state"],
                    "health": state["health"]["status"],
                    "first_issue": issues[0]["message"] if issues else None,
                }
            )
        if operational:
            try:
                alerts = service_alerts(self.settings, alerts, deployments)
                alerts.extend(delivery_alerts(self.settings))
            except READ_ERRORS as exc:
                _failure(errors, "通知复核", exc)
            alerts = project(self.settings, [*alerts, *children, *data_alerts])
        research_ok = "研究索引" not in errors
        deployment_ok = not any(
            area == "部署" or area.startswith("部署/") for area in errors
        )
        active = Counter(
            item["environment"] for item in deployments if item["lifecycle"] == "active"
        )
        mark("alerts")
        logging.getLogger("uvicorn.error").info(
            "overview local=%s stages_ms=%s", local, times
        )
        return OverviewSummary.model_validate(
            {
                "strategy_count": len(strategies) if research_ok else None,
                "experiment_count": experiment_counts.get("backtest", 0)
                + experiment_counts.get("research", 0)
                if research_ok
                else None,
                "dataset_count": dataset_counts["versions"],
                "generated_at": datetime.now(UTC).isoformat(),
                "counts": {
                    "strategies": len(strategies) if research_ok else None,
                    "factors": len(definitions) if research_ok else None,
                    "backtest_experiments": experiment_counts.get("backtest", 0)
                    if research_ok
                    else None,
                    "factor_experiments": experiment_counts.get("research", 0)
                    if research_ok
                    else None,
                    "paper_deployments": sum(
                        item["environment"] == "paper" for item in registered
                    )
                    if deployment_ok
                    else None,
                    "live_deployments": sum(
                        item["environment"] == "live" for item in registered
                    )
                    if deployment_ok
                    else None,
                    "active_paper": active["paper"]
                    if operational and deployment_ok
                    else None,
                    "active_live": active["live"]
                    if operational and deployment_ok
                    else None,
                    "completed_backtests": experiment_counts.get("completed", 0)
                    if research_ok
                    else None,
                    "research_feeds": coverage,
                    "latest_feed_at": updated,
                    "deployment_issues": len(affected)
                    if operational and deployment_ok
                    else None,
                    "datasets": dataset_counts["datasets"],
                    "dataset_versions": dataset_counts["versions"],
                    "audited_datasets": dataset_counts["audited"],
                },
                "errors": errors,
                "alerts": alerts,
                "deployments": deployment_rows,
                "recent_strategies": [
                    {
                        **{
                            key: value
                            for key, value in item.model_dump().items()
                            if key
                            in {
                                "strategy_id",
                                "name",
                                "description",
                                "strategy_functional_kind",
                                "experiment_count",
                                "last_experiment_at",
                                "backtest_engines",
                            }
                        },
                        "description": _brief(item.description),
                        "deployment_count": deployment_counts[item.strategy_id]
                        if deployment_ok
                        else None,
                    }
                    for item in sorted(
                        strategies,
                        key=lambda item: (
                            item.last_experiment_at or "",
                            item.strategy_id,
                        ),
                        reverse=True,
                    )[:6]
                ],
                "recent_experiments": [
                    {key: item[key] for key in RecentExperimentSummary.model_fields}
                    for item in recent_experiments
                ],
                "recent_backtest_experiments": experiments["backtest"],
                "recent_factor_experiments": experiments["research"],
                "recent_factors": [
                    {
                        "factor_id": item.factor_id,
                        "name": item.name,
                        "description": _brief(item.description),
                        "primary_kind": item.primary_kind,
                        "themes": item.tags.theme,
                        "research_count": factor_progress.get(item.factor_id, {}).get(
                            "research_count", 0
                        ),
                        "latest_research_at": factor_progress.get(
                            item.factor_id, {}
                        ).get("latest_research_at"),
                    }
                    for item in sorted(
                        definitions,
                        key=lambda item: (
                            factor_progress.get(item.factor_id, {}).get(
                                "latest_research_at"
                            )
                            or "",
                            item.factor_id,
                        ),
                        reverse=True,
                    )[:6]
                ],
                "infrastructure": {
                    "markets": markets,
                    "data_jobs": None
                    if not operational or "作业" in errors
                    else {
                        "total": len(recent_jobs),
                        "succeeded": sum(
                            item["phase"] == "idle" for item in recent_jobs
                        ),
                        "failed": sum(
                            item["phase"] == "failed" for item in recent_jobs
                        ),
                    },
                },
            }
        ).model_dump(mode="json")

    def _overview_index(self, recent_limit: int) -> tuple:
        """按数据库及定义身份缓存研究摘要，事实变更或读取错误立即使缓存失效。"""
        from .catalog_identity import catalog_identity

        paths = [self.settings.registry_path]
        wal = self.settings.registry_path.with_name(
            self.settings.registry_path.name + "-wal"
        )
        if wal.exists():
            paths.append(wal)
        identity = (
            tuple(file_identity(path) for path in paths),
            catalog_identity(self.settings),
            recent_limit,
        )
        cached = getattr(self, "_overview_index_cache", None)
        if cached is not None and cached[0] == identity:
            return cached[1]
        with self._index_lock:
            cached = getattr(self, "_overview_index_cache", None)
            if cached is not None and cached[0] == identity:
                return cached[1]
            return self._read_index(paths, identity, recent_limit)

    def _read_index(self, paths, identity, recent_limit):
        """校验目录记录后才填入缓存。"""
        strategies = self._strategy_summaries()
        strategy_ids = {item.strategy_id for item in strategies}
        definitions = list_factors(self.settings)
        factor_progress = self.registry.factor_progress()
        experiments = {}
        recent_experiments = self.registry._rows(
            "SELECT experiment_id, strategy_id, status, created_at, "
            "json_extract(list_json,'$.name') name, "
            "json_extract(list_json,'$.hypothesis') hypothesis, "
            "json_extract(list_json,'$.strategy_name') strategy_name "
            "FROM experiments ORDER BY created_at DESC,experiment_id DESC LIMIT ?",
            (recent_limit,),
        )
        for item in recent_experiments:
            RecentExperimentSummary.model_validate(dict(item))
        for mode in ("backtest", "research"):
            rows = self.registry._rows(
                "SELECT experiment_id,strategy_id,mode,status,list_json,list_version "
                "FROM experiments WHERE mode=? AND status='completed' "
                "ORDER BY created_at DESC,experiment_id DESC LIMIT ?",
                (mode, min(recent_limit, 3)),
            )
            if any(
                row["list_version"] != EXPERIMENT_LIST_VERSION or not row["list_json"]
                for row in rows
            ):
                raise ValueError("首页实验列表投影缺失或过期")
            experiments[mode] = []
            for row in rows:
                payload = json.loads(row["list_json"])
                if (
                    not isinstance(payload, dict)
                    or not set(RecentExperimentSummary.model_fields).union(
                        {"selected_engine"}
                    )
                    <= payload.keys()
                ):
                    raise ValueError("首页实验列表字段缺失")
                if any(
                    payload[key] != row[key]
                    for key in ("experiment_id", "strategy_id", "mode", "status")
                ):
                    raise ValueError("首页实验列表投影与索引身份不一致")
                item = experiment_preview(payload)
                if (
                    row["strategy_id"] is not None
                    and row["strategy_id"] not in strategy_ids
                ):
                    item["guide_example"] = False
                    item["result_note"] = "策略定义缺失：" + row["strategy_id"]
                OverviewExperiment.model_validate(item)
                experiments[mode].append(item)
        experiments = focus_rows(experiments)
        recent_ids = [
            item["experiment_id"] for items in experiments.values() for item in items
        ]
        targets: dict[str, list[str]] = {}
        if recent_ids:
            links = self.registry._rows(
                "SELECT DISTINCT experiment_id,factor_id FROM factor_instances "
                f"WHERE experiment_id IN ({','.join('?' for _ in recent_ids)}) "
                "ORDER BY factor_id",
                tuple(recent_ids),
            )
            for link in links:
                targets.setdefault(link["experiment_id"], []).append(link["factor_id"])
        for item in experiments["research"]:
            item["research_targets"] = targets.get(item["experiment_id"], [])
        experiment_counts = {
            row["mode"]: row["n"]
            for row in self.registry._rows(
                "SELECT mode,COUNT(*) n FROM experiments GROUP BY mode"
            )
        }
        experiment_counts["completed"] = self.registry._rows(
            "SELECT COUNT(*) n FROM experiments WHERE mode='backtest' "
            "AND status='completed'"
        )[0]["n"]
        dataset_counts = self.registry._rows(
            "SELECT COUNT(*) versions,"
            "COUNT(DISTINCT source_id || ':' || dataset_id) datasets,"
            "COUNT(DISTINCT CASE WHEN status='passed' "
            "THEN source_id || ':' || dataset_id END) audited "
            "FROM datasets"
        )[0]
        result = (
            strategies,
            definitions,
            factor_progress,
            experiments,
            recent_experiments,
            experiment_counts,
            dataset_counts,
        )
        if tuple(file_identity(path) for path in paths) == identity[0]:
            self._overview_index_cache = (identity, result)
        return result
