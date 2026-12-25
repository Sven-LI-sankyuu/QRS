"""独立巡检读取维护账本，复核调度、失败与已审计发布，再生成当期市场快报。"""

import hashlib
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from qrs.data.assets.feeds import get_feed, pipeline_feed_id
from qrs.data.assets.market_watch import MARKETS, WatchMarket
from qrs.io import read_json
from qrs.notifications import NotificationEvent, emit_notification
from qrs.notifications.contracts import NotificationPayload
from qrs.notifications.settings import load_settings
from qrs.notifications.store import NotificationStore
from qrs.storage.atomic import atomic_json

from .feed_schedule import schedule_window
from .market_notification import daily_key, publish_market_event
from .ops_store import DataOpsStore


def _record(settings, key):
    """按不可变身份查找投递决定和原目标，进度落盘中断时复用原决定。"""
    path = settings.storage_root / "notifications.db"
    if not path.exists():
        return None
    with closing(
        NotificationStore(path, initialize=False).connect(readonly=True)
    ) as db:
        row = db.execute(
            """SELECT r.event_id,r.reason,r.recorded_at,max(d.updated_at) last_result,
             e.created_at generated_at,
             json_extract(e.payload_json,
                '$.payload.metadata.published_at') published_at,
             json_extract(e.payload_json,'$.payload.metadata.revision') revision,
             group_concat(d.state) deliveries FROM routing_decisions r
             JOIN events e USING(event_id) LEFT JOIN
               deliveries d USING(event_id)
             WHERE r.event_id=? GROUP BY r.event_id""",
            (hashlib.sha256(key.encode()).hexdigest(),),
        ).fetchone()
        return dict(row) if row else None


def _emit(
    settings, config, key, group, pipeline, summary, at, *, recovered=False, **evidence
):
    """入箱后才能推进事故，错误诊断和数据原件留在本机。"""
    if record := _record(settings, key):
        return record["reason"] == "routed"
    event = NotificationEvent(
        event_id=hashlib.sha256(key.encode()).hexdigest(),
        environment="platform",
        category="health_alert",
        severity="info" if recovered else "error",
        title=pipeline["label"] + ("已恢复" if recovered else "维护失败"),
        dedupe_key=key,
        created_at=at,
        expires_at=at + timedelta(hours=12),
        details_url=config.link("data"),
        payload=NotificationPayload(
            summary=summary,
            metadata=dict(
                pipeline_id=pipeline["pipeline_id"],
                display_name=pipeline["label"],
                incident_group=group,
                display_timezone=config.display_timezone,
                subtype="recovery" if recovered else "fault",
                **evidence,
            ),
        ),
    )
    return bool(emit_notification(event, settings=settings))


def _open_incidents(settings):
    """用已入箱的事实重建未结事故，允许在写进度前退出。"""
    path = settings.storage_root / "notifications.db"
    opened = {}
    if not path.exists():
        return opened
    with closing(
        NotificationStore(path, initialize=False).connect(readonly=True)
    ) as db:
        for row in db.execute("""SELECT e.dedupe_key, r.reason,
              json_extract(e.payload_json,'$.payload.metadata') meta
            FROM events e JOIN routing_decisions r USING(event_id)
            WHERE e.dedupe_key GLOB 'data:*' ORDER BY e.rowid"""):
            meta = json.loads(row["meta"] or "{}")
            group = meta.get("incident_group")
            if not group:
                continue
            if meta.get("subtype") == "recovery":
                opened.pop(group, None)
            elif row["reason"] == "routed":
                opened.setdefault(group, {})[row["dedupe_key"]] = meta
    return opened


def _scope(row):
    """同一提供方连接故障和相同上游缺口各汇总一次，内容错误仍逐数据集负责。"""
    code = row["error_code"]
    if code.startswith("UPSTREAM_"):
        return [row["source_id"], row["target_date"], code]
    if code == "FEED_DEPENDENCY_NOT_READY":
        return [row["target_date"], code, row["error_summary"]]
    return [row[k] for k in ("pipeline_id", "source_id", "dataset_key")]


def reconcile_runs(store, config, pipelines, now, since):
    """按当前责任重放失败。恢复必须覆盖同一事故内所有已提醒目标。"""
    opened = _open_incidents(store.settings)
    active = {p["pipeline_id"]: p for p in pipelines}
    grouped = {}
    with store.connect(readonly=True) as db:
        for row in db.execute("""SELECT pipeline_id,source_id,dataset_key,run_id,
            started_at,finished_at,target_date,error_code,error_summary,next_retry_at,
            count(*) OVER scope attempts, min(started_at) OVER scope first_at
            FROM data_runs WHERE state='failed' AND trigger='scheduled'
            WINDOW scope AS (PARTITION BY pipeline_id,source_id,dataset_key,
                target_date,error_code) ORDER BY started_at DESC"""):
            p = active.get(row["pipeline_id"])
            if not p or any(p[k] != row[k] for k in ("source_id", "dataset_key")):
                continue
            group = (
                "data:" + hashlib.sha256(json.dumps(_scope(row)).encode()).hexdigest()
            )
            grouped.setdefault(group, {}).setdefault(
                (row["target_date"], row["error_code"]), {}
            ).setdefault(row["pipeline_id"], row)
        resolved = {
            row["run_id"]: dict(row)
            for row in db.execute(
                """SELECT f.run_id, done.run_id resolved_by, done.finished_at,
                done.published_revision FROM data_runs f JOIN data_runs done
              ON done.run_id=json_extract(f.metadata_json,'$.resolved_by')
              AND done.published_revision=json_extract(
                f.metadata_json,'$.resolved_revision')
              WHERE f.state='superseded' AND done.state='succeeded'
                AND done.finished_at>=?""",
                (since.isoformat(),),
            )
        }
    for group, failures in grouped.items():
        for identity, rows in failures.items():
            row = next(iter(rows.values()))
            at = datetime.fromisoformat(row["finished_at"])
            if at < since or now - at >= timedelta(hours=12):
                continue
            if (
                all(r["next_retry_at"] and r["attempts"] < 3 for r in rows.values())
                and identity[1] != "FEED_DEPENDENCY_NOT_READY"
            ):
                continue
            if any(
                (m["target_date"], m["error_code"]) == identity
                for m in opened.get(group, {}).values()
            ):
                continue
            first = min(r["first_at"] for r in rows.values())
            key = (
                group
                + ":"
                + hashlib.sha256(json.dumps([identity, first]).encode()).hexdigest()
            )
            p = active[row["pipeline_id"]]
            evidence = dict(
                run_id=row["run_id"],
                run_ids=[r["run_id"] for r in rows.values()],
                affected_pipelines=sorted(rows),
                error_code=row["error_code"],
                source_id=row["source_id"],
                target_date=row["target_date"],
                next_retry_at=row["next_retry_at"],
                automatic_retry=bool(row["next_retry_at"]),
            )
            if len(rows) > 1:
                p = dict(p, label="、".join(active[k]["label"] for k in sorted(rows)))
            if _emit(
                store.settings,
                config,
                key,
                group,
                p,
                row["error_summary"],
                at,
                **evidence,
            ):
                opened.setdefault(group, {})[key] = dict(
                    pipeline_id=p["pipeline_id"], display_name=p["label"], **evidence
                )
    outstanding = {}
    for group, events in opened.items():
        meta = next(iter(events.values()))
        names = {
            name
            for m in events.values()
            for name in m.get("affected_pipelines", [m["pipeline_id"]])
        }
        if not names.intersection(active):
            continue
        ids = {rid for m in events.values() for rid in m.get("run_ids", [m["run_id"]])}
        if group in grouped or not ids.issubset(resolved):
            outstanding[group] = sorted(ids)
            continue
        evidence = [resolved[rid] for rid in sorted(ids)]
        last = max(evidence, key=lambda r: r["finished_at"])
        _emit(
            store.settings,
            config,
            group + ":resolved:" + last["resolved_by"],
            group,
            dict(pipeline_id=meta["pipeline_id"], label=meta["display_name"]),
            "已核验同源发布覆盖全部未结目标",
            datetime.fromisoformat(last["finished_at"]),
            recovered=True,
            resolutions=evidence,
            affected_pipelines=sorted(names),
        )
    return outstanding


def market_status(store, config, pipeline, window, now, since):
    """核对交易日、正式发布、报告及回执，重抓与历史补数不触发第二份日报。"""
    from .market_watch import build_market_watch, previous_session

    market = WatchMarket(pipeline["pipeline_id"])
    spec = MARKETS[market]
    session = previous_session(now, market, store.settings)
    key = daily_key(spec.storage_key, session)
    result = dict(session=session)
    if session != window["target_date"]:
        return dict(result, state="waiting_window")
    if record := _record(store.settings, key):
        return dict(result, state="recorded", **record)
    due = datetime.fromisoformat(window["due_at"])
    if now >= due + timedelta(hours=24):
        return dict(result, state="missed")
    with store.connect(readonly=True) as db:
        row = db.execute(
            """SELECT finished_at,published_revision FROM data_runs WHERE
            pipeline_id=? AND source_id=? AND dataset_key=? AND target_date=? AND
              state='succeeded'
            AND trigger='scheduled' AND published_revision IS NOT NULL ORDER BY
              finished_at DESC LIMIT 1""",
            (market.value, pipeline["source_id"], pipeline["dataset_key"], session),
        ).fetchone()
    if not row:
        return dict(result, state="waiting_data")
    if datetime.fromisoformat(row["finished_at"]) < since:
        return dict(result, state="before_delivery_cutoff")
    snapshot = build_market_watch(
        session,
        revision=row["published_revision"],
        settings=store.settings,
        now=now,
        market=market,
        source_id=pipeline["source_id"],
    )
    publish_market_event(
        store.settings,
        snapshot,
        spec.title,
        publication=dict(row),
        now=max(now, datetime.fromisoformat(snapshot.generated_at)),
    )
    return dict(
        result,
        state="recorded",
        **_record(store.settings, key),
    )


def check_data(settings, now=None):
    """只巡检承诺自动维护的范围，调度停摆只报告一次，逐市场独立留证。"""
    now = now or datetime.now(UTC)
    store = DataOpsStore(settings, initialize=False)
    config = load_settings(settings.config_root / "notifications")
    root = settings.storage_root / "health_probes"
    path = root / "data.json"
    previous = read_json(path) if path.exists() else {}
    result = dict(
        state="inactive",
        updated_at=now.isoformat(),
        pipelines={},
        opened=previous.get("opened", {}),
    )
    active = [
        p for p in store.pipelines() if p["enabled"] and p["schedule_rule"] != "manual"
    ]
    if previous.get("updated_at") and now < datetime.fromisoformat(
        previous["updated_at"]
    ):
        return previous
    result["history"] = previous.get("history", [])
    result["subscriptions"] = {}
    for key, selected in [
        ("data", config.data_alerts),
        *(
            (
                p["pipeline_id"],
                config.market_watch
                and (config.markets is None or p["pipeline_id"] in config.markets),
            )
            for p in active
            if p["kind"] == "market_watch"
        ),
    ]:
        if selected and config.enabled:
            result["subscriptions"][key] = previous.get("subscriptions", {}).get(
                key, now.isoformat() if "subscriptions" in previous else None
            )
    if (
        not active
        or not config.enabled
        or not (config.data_alerts or config.market_watch)
    ):
        atomic_json(path, result)
        return result
    since = datetime.fromisoformat(read_json(root / "activation.json")["activation_at"])
    since = max(since, config.delivery_since or since)

    def cutoff(key):
        """停订后重新启用只接收此后的事实。"""
        at = result["subscriptions"].get(key)
        return max(since, datetime.fromisoformat(at)) if at else since

    with store.connect(readonly=True) as db:
        row = db.execute(
            "SELECT * FROM scheduler_heartbeats WHERE scheduler_id='data'"
        ).fetchone()
    from .scheduler import scheduler_alive

    live = scheduler_alive(row, now)
    result.update(
        state="healthy" if live else "failed", scheduler=dict(row) if row else None
    )
    if not live and config.data_alerts:
        first = previous.get("offline_since") or now.isoformat()
        result["offline_since"] = first
        atomic_json(path, result)
        _emit(
            settings,
            config,
            "scheduler:" + first,
            "scheduler:" + first,
            dict(pipeline_id="scheduler", label="数据调度"),
            "自动维护中断，请核对调度进程和心跳",
            datetime.fromisoformat(first),
            affected_pipelines=[p["pipeline_id"] for p in active],
        )
    elif live and config.data_alerts and (first := previous.get("offline_since")):
        result["history"].append(
            dict(started_at=first, ended_at=now.isoformat(), code="scheduler")
        )
        fault = _record(settings, "scheduler:" + first)
        if fault and fault["reason"] == "routed":
            _emit(
                settings,
                config,
                "scheduler:resolved:" + first,
                "scheduler:" + first,
                dict(pipeline_id="scheduler", label="数据调度"),
                "数据调度心跳已恢复，发布进度按各任务独立核对",
                now,
                recovered=True,
            )
    monitored = []
    for p in active:
        name = p["pipeline_id"]
        if not config.data_alerts and (
            p["kind"] != "market_watch"
            or (config.markets is not None and name not in config.markets)
        ):
            continue
        item = result["pipelines"][name] = {}
        try:
            feed = pipeline_feed_id(name, p["source_id"], settings)
            if (store.source_decision(feed) or {}).get("state") in {
                "suspended",
                "retired",
            }:
                item.update(state="inactive")
                continue
            definition = get_feed(feed, settings)
            window = schedule_window(
                p["schedule_rule"], definition.scheduling_timezone, now
            )
            item.update(window)
            monitored.append(p)
            with store.connect(readonly=True) as db:
                last = db.execute(
                    """SELECT finished_at,published_revision,started_at FROM data_runs
                    WHERE pipeline_id=? AND source_id=? AND dataset_key=? AND
                      state='succeeded'
                    AND target_date=? ORDER BY finished_at DESC LIMIT 1""",
                    (name, p["source_id"], p["dataset_key"], window["target_date"]),
                ).fetchone()
                recent = db.execute(
                    """SELECT started_at, finished_at FROM data_runs
                    WHERE pipeline_id=? AND source_id=? AND dataset_key=?
                      AND state='succeeded' AND trigger='scheduled'
                    ORDER BY finished_at DESC LIMIT 1""",
                    (name, p["source_id"], p["dataset_key"]),
                ).fetchone()
            item["publication"] = dict(last) if last else None
            if recent and window["next_run_at"]:
                elapsed = datetime.fromisoformat(
                    recent["finished_at"]
                ) - datetime.fromisoformat(recent["started_at"])
                item.update(
                    last_success=recent["finished_at"],
                    last_duration_seconds=elapsed.total_seconds(),
                    seconds_until_next_run=(
                        datetime.fromisoformat(window["next_run_at"]) - now
                    ).total_seconds(),
                )
            if (
                not last
                and window["due_at"]
                and now - datetime.fromisoformat(window["due_at"])
                > timedelta(minutes=30)
            ):
                item.update(state="missing_publication")
                result["state"] = "failed"
            if (
                config.market_watch
                and p["kind"] == "market_watch"
                and (config.markets is None or name in config.markets)
            ):
                item["report"] = market_status(
                    store, config, p, window, now, cutoff(name)
                )
                old = previous.get("pipelines", {}).get(name, {})
                last_report = old.get("report", {})
                if last_report.get("state") in {"waiting_data", "missed"} and (
                    old.get("target_date") != window.get("target_date")
                    or item["report"]["state"] == "recorded"
                ):
                    result["history"].append(
                        dict(
                            code="report",
                            pipeline_id=name,
                            target_date=old.get("target_date"),
                            started_at=old.get("due_at"),
                            ended_at=now.isoformat(),
                            reason="recovered"
                            if old.get("target_date") == window.get("target_date")
                            else "expired",
                        )
                    )
                if item["report"]["state"] in {"waiting_data", "missed"}:
                    result["state"] = "failed"
        except Exception as error:
            item.update(
                state="failed", error_type=type(error).__name__, message=str(error)
            )
            result["state"] = "failed"
    if config.data_alerts:
        # 发布证据与送达进度分别提交，发件箱不可写时仍保留本轮业务判断。
        atomic_json(path, result)
        result["opened"] = reconcile_runs(store, config, monitored, now, cutoff("data"))
        if result["opened"]:
            result["state"] = "failed"
    atomic_json(path, result)
    return result
