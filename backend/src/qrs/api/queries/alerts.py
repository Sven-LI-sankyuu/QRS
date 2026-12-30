"""将各领域已提交的责任与核验结果投影为跨页问题，不推进时钟或改变业务状态。"""

import hashlib
from datetime import UTC, datetime
from urllib.parse import quote

from qrs.io import read_json
from qrs.notifications.query.misses import digest, misses


def identify(alert, workspace=None):
    """同一责任有稳定身份，只有原始发生依据变化才开启新批次。"""
    identity = [
        str(workspace),
        alert.pop("owner", alert["source"]),
        alert.pop("scope", None),
    ]
    alert["issue_id"] = digest(identity)[:24]
    alert["occurrence"] = digest([identity, alert.pop("episode", None)])[:24]


def project(settings, alerts):
    """只在已经可见的责任之间去重，独立账户责任排在首位。"""
    result = {}
    for item in alerts:
        if "occurrence" not in item:
            identify(item, settings.storage_root)
        item.setdefault("phase", "current")
        result.setdefault(item["occurrence"], item)
    from collections import Counter

    groups = Counter(
        row.get("cause_id") for row in result.values() if row["phase"] == "current"
    )
    for row in result.values():
        if row["phase"] != "current" or groups[row.get("cause_id")] < 2:
            row.pop("cause_id", None)
    ordered = sorted(
        result.values(),
        key=lambda r: (
            ("current", "review", "history").index(r["phase"]),
            r.get("priority", 1),
            bool(r.get("cause_id")),
            r["severity"] != "error",
        ),
    )
    for item in ordered:
        item.pop("priority", None)
    return ordered


def delivery_alerts(settings, deployment_id=None):
    """历史复核仅展示影响与结论，机密诊断限本机命令核对。"""
    result = []
    for group in misses(settings, deployment_id):
        records = group["records"]
        review = group["review"]
        name = group["deployment_id"]
        result.append(
            dict(
                source="notification:" + (name or "platform"),
                severity="warning",
                code="missed_delivery",
                title="到期漏投",
                detail=f"{len(records)} 条未送达",
                target_path="/deployments/" + quote(name, safe="") if name else "/",
                owner="delivery",
                scope=group["issue_id"],
                episode=group["occurrence"],
                phase="history" if review else "review",
                condition="reviewed" if review else "missed",
                started_at=min(r["created_at"] for r in records),
                checked_at=review["reviewed_at"]
                if review
                else max(r["updated_at"] for r in records),
                ended_at=review["reviewed_at"] if review else None,
                evidence=[r["delivery_id"] + " · " + r["expires_at"] for r in records],
                action=review["conclusion"] if review else "核对影响和补发决定",
                pending_count=len(records),
            )
        )
    return result


def _condition(value):
    """持续事故的确认和恢复只读取最近一次有效巡检。"""
    if value.get("ended_at") and value.get("closed_reason"):
        return value["closed_reason"]
    if value.get("verification_interrupted"):
        return "unverified"
    if at := value.get("updated_at"):
        if (
            not 0
            <= (datetime.now(UTC) - datetime.fromisoformat(at)).total_seconds()
            < 45
        ):
            return "unverified"
    return value.get("state", "open")


def deployment_alerts(settings, item):
    """从部署状态和同一份巡检提取订单、观察与历史，按原请求逐笔投影。"""
    name = item["deployment_id"]
    state = item["status"]
    health = state["health"]
    path = settings.storage_root / "health_probes" / (name + ".json")
    try:
        probe = read_json(path)
    except (OSError, ValueError):
        probe = {}
    families = probe.get("families", {})
    current = {(i["source"], i["code"]): i for i in health["active_issues"]}
    records = []
    for family, value in families.items():
        source, code, tier = family.split(":")
        issue = current.pop((source, code), None)
        if value.get("state") == "suspecting":
            continue
        if value.get("state") in {"open", "flapping", "recovering"}:
            if source == "market" and state.get("lifecycle") != "active" and not issue:
                continue
            previous = next(iter(value.get("issues", [])), {})
            records.append((source, code, issue or previous, value, False))
        elif issue:
            current[source, code] = issue
    for (source, code), issue in current.items():
        if source == "observation" and (
            observer := (state.get("observers") or {}).get(code)
        ):
            if probe:
                # 正常巡检负责连续确认，未确认的瞬态保留在状态明细。
                continue
            # 巡检原件缺失时仍展示现场故障，不能把查不到批次当作健康。
            records.append(
                (
                    source,
                    code,
                    issue,
                    dict(
                        release=observer.get("release"), verification_interrupted=True
                    ),
                    False,
                )
            )
            continue
        records.append((source, code, issue, {}, False))
    for value in probe.get("history", []):
        source, code, _ = value["family"].split(":")
        records.append(
            (source, code, next(iter(value.get("issues", [])), {}), value, True)
        )
    result = []
    target = "/deployments/" + quote(name, safe="")
    for source, code, issue, value, ended in records:
        evidence = []
        owner = "deployment:" + name + ":" + source
        scope = [code]
        episode = value.get("incident_seq") or issue.get("episode")
        if source == "observation":
            observer = (
                ((state.get("observers") or {}).get(code) or {}) if not ended else {}
            )
            scope.append(value.get("release"))
            process = observer.get("process") or value.get("service_state")
            if process:
                evidence.append(process)
            evidence.append(
                observer.get("at")
                or value.get("snapshot_at")
                or issue.get("observed_at")
                or "missing_snapshot"
            )
        if issue.get("evidence_gap"):
            evidence.append("broker_receipt_missing")
        refs = issue.get("pending_ids", [])
        if not refs and (value.get("responsibilities") or issue.get("references")):
            from qrs.deployment.definition.deployment_registry import Deployments

            instance = Deployments(settings).get(name)
            refs = [
                hashlib.sha256(
                    f"{instance.environment}:{instance.account_digest}:{r}".encode()
                ).hexdigest()[:16]
                for r in (value.get("responsibilities") or issue["references"])
            ]
        for ref in refs or [None]:
            result.append(
                dict(
                    source=owner,
                    owner="account" if ref else owner,
                    scope=[code, ref] if ref else scope,
                    episode=ref or episode,
                    code=code,
                    priority=0
                    if ref or source in {"risk", "account", "runtime"}
                    else 1,
                    pending_count=1 if ref else None,
                    severity=issue.get("severity")
                    or (
                        "warning"
                        if health["status"] in {"stale", "offline"}
                        else "error"
                    ),
                    title=item["name"],
                    detail="原委托结果待核对" if ref else issue.get("message", code),
                    evidence=evidence + ([ref] if ref else []),
                    started_at=value.get("started_at") or issue.get("observed_at"),
                    checked_at=value.get("ended_at")
                    or value.get("updated_at")
                    or issue.get("checked_at"),
                    ended_at=value.get("ended_at"),
                    condition=_condition(value),
                    phase="history" if ended else "current",
                    target_path=target,
                )
            )
    return result


def service_alerts(settings, rows, deployments):
    """仅在同一观察发布有可见的子项时并入服务证据，其他进程仍独立展示。"""
    result = []
    observers = {
        code: (item["deployment_id"], obs)
        for item in deployments
        for code, obs in (item["status"].get("observers") or {}).items()
    }
    for alert in rows:
        service = alert["source"].removeprefix("ops:")
        if service in observers:
            _, obs = observers[service]
            if (
                obs.get("process")
                in {"crashed_locked", "circuit_open", "stopped", "backing_off"}
                and obs.get("release")
                and obs.get("state") == "failed"
            ):
                continue
        result.append(alert)
    directory = settings.storage_root / "notification-incidents"
    legacy = settings.runtime_root / "notification-incidents"
    files = {
        p.name: p
        for p in legacy.glob("*.json")
        if not (directory / p.name).with_suffix(".registered").exists()
    }
    files.update({p.name: p for p in directory.glob("*.json")})
    active = {a["source"]: a for a in result}
    for p in files.values():
        try:
            value = read_json(p)
        except (ValueError, OSError, TypeError):
            continue
        source = "ops:" + p.stem
        for record in [*value.get("history", []), value]:
            ended = record.get("ended_at")
            if record is value and record.get("state") not in {
                "open",
                "recovering",
                "flapping",
            }:
                continue
            row = active.get(source) if not ended else None
            if row is None:
                row = dict(
                    source=source,
                    title=p.stem,
                    severity="warning",
                    target_path="/",
                    detail="服务运行状态待核实" if not ended else "服务运行中断",
                )
                result.append(row)
            row.pop("cause_id", None)
            row.update(
                episode=record.get("incident_seq"),
                condition=_condition(record),
                phase="history" if ended else "current",
                started_at=record.get("started_at"),
                checked_at=ended or record.get("updated_at"),
                ended_at=ended,
            )
    return result


def data_records(store, jobs, sessions, assets):
    """按可见的原运行和同源发布核对每一天，保留各日期的原始证据。"""
    from qrs.data.assets.feeds import pipeline_feed_id

    result = []
    if not store.path.is_file():
        return result
    active = {
        job["pipeline_id"]: job
        for job in jobs
        if job["kind"] == "maintenance" and job["enabled"]
    }
    covered = set()
    for name, session in sessions.items():
        if session.get("unverified"):
            result.append(
                dict(
                    source="market_watch:" + name,
                    title=name,
                    code="unverified",
                    severity="warning",
                    condition="unverified",
                    detail="行情范围无法核实",
                    target_path="/market-watch?market=" + name,
                )
            )
    for name, job in active.items():
        target = job["target_date"]
        feed = pipeline_feed_id(name, job["provider"], store.settings)
        path = "/data?pipeline=" + quote(name, safe="")
        if job.get("scheduler_status") == "stopped" and not any(
            r.get("code") == "SCHEDULER_HEARTBEAT_STALE" for r in result
        ):
            result.append(
                dict(
                    source="scheduler",
                    title="数据调度",
                    code="SCHEDULER_HEARTBEAT_STALE",
                    target_path="/data",
                    detail="调度心跳中断",
                    severity="error",
                    episode=job.get("scheduler_started_at"),
                )
            )
        if job["failures"] or name in sessions:
            continue
        if target and job.get("freshness") in {"missing", "lagging"}:
            covered.add((feed, "FEED_LAGGING"))
            result.append(
                dict(
                    source="publication:" + feed,
                    scope=target,
                    title=job["label"],
                    target_path=path,
                    severity="warning",
                    code="FEED_LAGGING",
                    detail="待发布 " + target,
                )
            )
    path = store.settings.storage_root / "health_probes/data.json"
    if path.exists():
        try:
            probe = read_json(path)
        except (OSError, ValueError, TypeError):
            # 业务作业和覆盖仍可独立核对，巡检原件错误由通知来源投影报告。
            probe = {}
        for name, item in probe.get("pipelines", {}).items():
            if name not in active or not item.get("publication"):
                continue
            report = item.get("report") or {}
            if report.get("state") in {"waiting_data", "missed"} or (
                item.get("state") == "failed" and name in sessions
            ):
                result.append(
                    dict(
                        source="report:" + name,
                        scope=item.get("target_date"),
                        title=active[name]["label"],
                        severity="warning",
                        detail="已发布，报告仍待核实",
                        code="report_missing",
                        target_path="/market-watch?market=" + name,
                        started_at=item.get("due_at"),
                        checked_at=probe.get("updated_at"),
                    )
                )
        for record in probe.get("history", []):
            name = record.get("pipeline_id")
            if name and name not in active:
                continue
            result.append(
                dict(
                    source="report:" + name if name else "scheduler",
                    scope=record.get("target_date"),
                    episode=None if name else record.get("started_at"),
                    phase="history",
                    condition=record.get("reason", "recovered"),
                    title=active[name]["label"] if name else "数据调度",
                    severity="warning",
                    detail="报告缺失" if name else "数据调度中断",
                    target_path="/market-watch?market=" + name if name else "/data",
                    started_at=record["started_at"],
                    checked_at=record["ended_at"],
                    ended_at=record["ended_at"],
                )
            )
    for row in store.resolved_failures():
        name = row["pipeline_id"]
        if name not in active:
            continue
        job = active[name]
        day = row["target_date"]
        if (
            row["source_id"] != job["provider"]
            or row["dataset_key"] != job["source_id"] + ":" + job["dataset_id"]
        ):
            continue
        result.append(
            dict(
                source="data_job:" + job["job_id"],
                scope=[row["source_id"], job["dataset_id"], row["error_code"], day],
                episode=row["first_at"],
                severity="warning",
                title=job["label"],
                code=row["error_code"],
                detail=f"{day} · {row['error_code']}",
                phase="history",
                condition="recovered",
                started_at=row["first_at"],
                checked_at=row["finished_at"],
                ended_at=row["finished_at"],
                target_path="/data?pipeline=" + quote(name, safe=""),
                related_path="/market-watch?market=" + name
                if name in sessions
                else None,
                evidence=[row["published_revision"]],
            )
        )
    for record in assets:
        feed, code = record["feed_id"], record["code"]
        if (feed, code) in covered:
            continue
        result.append(
            dict(
                source="asset:" + feed,
                scope=code,
                episode=record["revision"],
                severity="warning",
                title=feed,
                detail=record["detail"],
                target_path="/data",
                code=code,
                started_at=record["at"],
                checked_at=record["at"],
                evidence=record["evidence"],
            )
        )
    return result
