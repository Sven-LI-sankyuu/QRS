"""按部署声明核对交易时段、本地发布及账户证据。查询不创建目录、连接券商或改变权限。"""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from pydantic import Field
from yaml import YAMLError

from qrs.contracts import StrictModel
from qrs.data.assets.feed_evidence import feed_header
from qrs.deployment.observation.broker_observation import account_database
from qrs.deployment.releases.input_revisions import require_session_input
from qrs.io import read_json, read_yaml, sha256_file


class Schedule(StrictModel):
    """使用交易所日历或固定 UTC 周期。预期运行和通知均须显式配置。"""

    calendar: str
    entry_minutes: int = Field(gt=0)
    instrument_check_minutes_before: int = Field(default=0, ge=0)
    prepare_minutes_before: int = Field(default=0, ge=0)
    cycle_minutes: int | None = Field(default=None, gt=0)
    feeds: list[str] = []
    input_directory: str | None = None
    stages: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]] = []
    services: list[str] = []
    rest: list[str] = []
    alerts: bool = False
    freshness_seconds: int = Field(default=180, gt=0)


def session_times(plan, now, *, upcoming=False):
    """会话标签由交易所给出，跨夜时从前一自然日寻找覆盖当前时刻的会话。"""
    if plan.cycle_minutes:
        if plan.calendar != "UTC":
            raise ValueError("固定周期须声明 UTC")
        seconds = plan.cycle_minutes * 60
        opened = datetime.fromtimestamp(int(now.timestamp()) // seconds * seconds, UTC)
        return (
            opened.isoformat(),
            (opened - timedelta(seconds=seconds)).isoformat(),
            opened,
            opened + timedelta(seconds=seconds),
        )
    import exchange_calendars as calendars

    cal = calendars.get_calendar(plan.calendar)
    local = now.astimezone(cal.tz).date()
    for label in cal.sessions_in_range(
        local - timedelta(days=1), local + timedelta(days=14)
    ):
        opened = cal.session_open(label).to_pydatetime()
        closed = cal.session_close(label).to_pydatetime()
        if opened <= now < closed or (
            (upcoming or label.date() == local) and now < opened
        ):
            return (
                str(label.date()),
                str(cal.previous_session(label).date()),
                opened,
                closed,
            )
    return None


def _one(path, sql, args=()):
    """数据库缺失时保留未知，不通过初始化存储来查询。"""
    if not path.is_file():
        return None
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        db.row_factory = sqlite3.Row
        row = db.execute(sql, args).fetchone()
        return dict(row) if row else None


def _feed(settings, feed, prior, now):
    """只接受原件摘要、身份和覆盖相符的审计版本。进度及失败单独显示。"""
    record = _one(
        settings.registry_path,
        "SELECT * FROM feed_revisions WHERE feed_id=? AND start<=? AND end_exclusive>? "
        "AND audit_state='passed' ORDER BY created_at DESC LIMIT 1",
        (feed, prior, prior),
    )
    if record:
        file = Path(record["path"]) / "manifest.json"
        if not record["manifest_sha256"]:
            raise ValueError("发布版本缺少摘要")
        manifest = feed_header(file, record["manifest_sha256"])
        if (
            any(value != record[key] for key, value in manifest.items())
            or datetime.fromisoformat(record["created_at"]) > now
        ):
            raise ValueError("发布版本不符")
        return dict(
            state="verified",
            at=record["created_at"],
            version=record["revision"],
            evidence=str(file),
        )
    run = _one(
        settings.storage_root / "data_ops.db",
        "SELECT * FROM data_runs WHERE pipeline_id=? AND target_date=? "
        "ORDER BY started_at DESC LIMIT 1",
        (feed, prior),
    )
    if not run or datetime.fromisoformat(run["started_at"]) > now:
        return dict(state="missing")
    return dict(
        state={"failed": "failed", "running": "pending"}.get(run["state"], "unknown"),
        at=run["finished_at"] or run["started_at"],
        evidence=run["run_id"],
    )


def _release(root, instance, ledger):
    """只信账户发送者绑定的冻结发布，独立观察发布不能覆盖执行身份。"""
    sender = _one(ledger, "SELECT * FROM active_sender WHERE id=1")
    if (
        not sender
        or sender["deployment"] != instance.deployment_id
        or sender["journal"] != sender["release"]
    ):
        raise ValueError("账户发送归属未知")
    release = sender["release"]
    if not release or Path(release).name != release or release == "..":
        raise ValueError("发布身份无效")
    registered = read_json(root / "releases" / (release + ".json"))
    bundle = root / "release_bundles" / release
    receipt = read_json(bundle / "release.json")
    file = bundle / "deployment.yaml"
    manifest = read_yaml(file)
    if (
        sha256_file(bundle / "release.json") != registered["sha256"]
        or receipt["files"]["deployment.yaml"] != sha256_file(file)
        or any(
            r["deployment_id"] != instance.deployment_id or r["release_id"] != release
            for r in (registered, receipt, manifest)
        )
        or manifest["strategy_id"] != instance.strategy_id
        or manifest["account_digest"] != instance.account_digest
        or manifest["environment"] != instance.environment
        or manifest.get("observation_only")
        or not manifest["execution_policy"]["allow_order_submission"]
    ):
        raise ValueError("发布核验未通过")
    return manifest, root / "journals" / sender["journal"] / "events.sqlite3"


ERRORS = (
    YAMLError,
    KeyError,
    ValueError,
    TypeError,
    OSError,
    sqlite3.Error,
    IndexError,
)


def _submission_checks(ledger):
    """交易结果以原账本为准。历史读取成功并不证明原票已核平。"""
    if not _one(
        ledger, "SELECT name FROM sqlite_master WHERE name='broker_submissions'"
    ):
        return []
    pending = _one(
        ledger,
        "SELECT client_id FROM broker_submissions WHERE result IS NULL "
        "ORDER BY rowid LIMIT 1",
    )
    if not pending:
        return []
    receipt = None
    if _one(
        ledger, "SELECT name FROM sqlite_master WHERE name='broker_submission_checks'"
    ):
        receipt = _one(
            ledger,
            "SELECT body FROM broker_submission_checks WHERE client_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (pending["client_id"],),
        )
    if receipt is None:
        return [dict(owner="account", name="lookup", state="missing")]
    item = json.loads(receipt["body"])
    result = [
        dict(
            owner="account",
            name="lookup",
            state="verified" if item["state"] == "unmatched" else "failed",
            at=item["end_exclusive"],
            start=item["start"],
        )
    ]
    if item["state"] == "clock_gap":
        result.append(
            dict(
                owner="account",
                name="clock",
                state="verified",
                at=item["clock"][1],
                start=item["clock"][0],
            )
        )
        result.append(
            dict(
                owner="account",
                name="gap",
                state="blocked",
                at=item["gap"][1],
                start=item["gap"][0],
            )
        )
    if item["state"] == "unmatched":
        result.append(dict(owner="account", name="unmatched", state="blocked"))
    return result


def payment_check(directory, opened, now, release):
    """只认本交易日、当前发布的最新检查。首次异常与恢复分列，不返还账户原件。"""
    latest = directory / "preopen-payment.json"
    first = directory / "preopen-payment-warning.json"
    if not (latest.exists() or first.exists()):
        return None
    result = dict(
        owner="account",
        name="payment",
        state="unknown",
        advisory=True,
        deadline=opened.isoformat(),
    )
    try:
        if first.exists():
            original = read_json(first)
            first_at = datetime.fromisoformat(original["at"])
            if (
                not original["reasons"]
                or first_at > now
                or datetime.fromisoformat(original["session_open"]) != opened
            ):
                return result
            result["first_at"] = first_at.isoformat()
        row = read_json(latest)
        at, valid, check = [
            datetime.fromisoformat(row[k]) for k in ("at", "valid_until", "next_check")
        ]
        if (
            not release
            or row["release"] != release
            or datetime.fromisoformat(row["session_open"]) != opened
            or not at <= now
            or not (at <= valid <= opened and at <= check <= opened)
            or (result.get("first_at") and first_at > at)
            or not isinstance(row["reasons"], list)
            or row["advisory_only"] is not True
        ):
            return result
        result.update(
            at=at.isoformat(),
            valid_until=valid.isoformat(),
            next_check=check.isoformat(),
        )
        if now >= valid:
            result["state"] = "stale"
        elif row["reasons"]:
            result["state"] = "pending"
        else:
            result["state"] = "verified"
        if row.get("recovered_at"):
            recovered = datetime.fromisoformat(row["recovered_at"])
            if result.get("first_at") and first_at <= recovered <= at:
                result["recovered_at"] = recovered.isoformat()
        return result
    except ERRORS:
        return result


def warm_scheduled_feeds(settings, instances):
    """预读已登记时段依赖的清单头。只复用原件核验，正式查询重选版本和时段。"""
    now = datetime.now(UTC)
    targets = set()
    log = logging.getLogger(__name__)
    for instance in instances:
        path = settings.config_root / "deployments" / (instance.deployment_id + ".yaml")
        try:
            if not path.is_file():
                continue
            plan = Schedule.model_validate(read_yaml(path))
            if not plan.feeds or (
                not plan.cycle_minutes and plan.calendar != instance.calendar
            ):
                continue
            times = session_times(plan, now, upcoming=True)
            if times:
                targets.update((feed, times[1]) for feed in plan.feeds)
        except ERRORS as exc:
            log.warning("部署时段预读失败，查询时重新检查 %s", type(exc).__name__)
    for feed, prior in sorted(targets):
        try:
            _feed(settings, feed, prior, now)
        except ERRORS as exc:
            log.warning("部署数据清单预读失败，查询时重新检查 %s", type(exc).__name__)


def readiness(settings, instance, status, now=None):
    """逐项报告并行阻断。结果仅用于说明，不作为发送许可。"""
    name = instance.deployment_id
    path = settings.config_root / "deployments" / (name + ".yaml")
    if not path.is_file():
        now = now or datetime.now(UTC)
        observers = status.get("observers")
        checks = (
            _submission_checks(account_database(settings, instance))
            if status.get("observation_source") == "broker"
            else []
        )
        if not observers and not checks:
            return None
        for item in (observers or {}).values():
            if item["state"] != "stopped":
                checks.append(
                    dict(
                        owner="account",
                        name="observation",
                        state=item["state"],
                        at=item.get("at") or item.get("last_complete_at"),
                        version=item["release"],
                    )
                )
                if item.get("last_complete_at"):
                    checks.append(
                        dict(
                            owner="operations",
                            name="observer",
                            state=item["state"],
                            at=item.get("checked_at"),
                            evidence=item["service"],
                        )
                    )
        checks.append(
            dict(
                owner="operations",
                name="execution",
                state="verified"
                if status["lifecycle"] == "active"
                and status["execution_gate"]["state"] == "armed"
                else "blocked",
            )
        )
        return dict(
            phase="unscheduled", as_of=now.isoformat(), checks=checks, alerts=False
        )
    plan = Schedule.model_validate(read_yaml(path))
    if plan.calendar != instance.calendar and not plan.cycle_minutes:
        raise ValueError("时段日历与部署不一致")
    # 在确定本轮截止前读取进程心跳，避免慢查询把稍后写入的新心跳误判为未来。
    services = _service_rows(settings, name) if plan.services else None
    now = now or datetime.now(UTC)
    times = session_times(plan, now)
    result = dict(as_of=now.isoformat(), checks=[], alerts=False)
    market_closed = times is None
    if market_closed:
        times = session_times(plan, now, upcoming=True)
        if not times:
            raise ValueError("无法确定下一交易时段")
    label, prior, opened, closed = times
    deadline = opened - timedelta(minutes=plan.prepare_minutes_before)
    end = min(closed, opened + timedelta(minutes=plan.entry_minutes))
    phase = (
        "closed"
        if market_closed
        else "rest"
        if label in plan.rest
        else "preparing"
        if now < opened
        else "entry"
        if now < end
        else "outside"
    )
    result.update(
        session=label,
        phase=phase,
        deadline=deadline.isoformat(),
        entry_start=opened.isoformat(),
        entry_end=end.isoformat(),
        alerts=plan.alerts and phase in {"preparing", "entry"},
    )
    checks = result["checks"]
    root = settings.storage_root / "deployments" / name
    ledger = account_database(settings, instance)

    checks.extend(_submission_checks(ledger))
    for feed in plan.feeds:
        try:
            fact = _feed(settings, feed, prior, now)
        except ERRORS:
            fact = dict(state="unknown")
        checks.append(dict(owner="data", name=feed, **fact))
    for stage in plan.stages:
        file = root / "readiness" / label / (stage + ".json")
        fact = dict(state="missing")
        try:
            if file.exists():
                row = read_json(file)
                if (
                    row["session"] != label
                    or row["stage"] != stage
                    or datetime.fromisoformat(row["at"]) > now
                    or (
                        row.get("state", "verified") == "verified"
                        and sha256_file(Path(row["result"])) != row["sha256"]
                    )
                    or any(
                        not any(
                            item["name"] == key and item.get("version") == version
                            for item in checks
                        )
                        for key, version in row["feeds"].items()
                    )
                ):
                    raise ValueError("阶段回执过期")
                state = row.get("state", "verified")
                if state not in {"pending", "failed", "verified", "missing"}:
                    raise ValueError("阶段状态无效")
                fact = dict(state=state, at=row["at"], evidence=str(file))
        except ERRORS:
            fact = dict(state="unknown", evidence=str(file))
        checks.append(dict(owner="strategy", name=stage, **fact))
    revision = None
    if plan.input_directory:
        directory = root / plan.input_directory
        if not directory.resolve().is_relative_to(root.resolve()):
            raise ValueError("输入目录必须属于当前部署")
        fact = dict(state="missing", evidence=str(directory))
        try:
            for file in sorted(directory.glob("*.json"), reverse=True):
                raw = read_json(file)
                if (
                    raw.get("publish_before")
                    and datetime.fromisoformat(raw["publish_before"]) == deadline
                ):
                    revision = require_session_input(
                        directory, raw["digest"], instance.strategy_id, deadline, now
                    )
                    fact.update(
                        state="verified",
                        at=revision.committed_at.isoformat(),
                        version=revision.digest,
                    )
                    result["submitted_at"] = fact["at"]
                    break
        except ERRORS:
            fact.update(state="unknown")
        checks.append(dict(owner="strategy", name="input", **fact))
    history_start = None
    try:
        manifest, journal = _release(root, instance, ledger)
        if declared := manifest.get("observation", {}).get("statement_start"):
            history_start = datetime.fromisoformat(declared)
        params = manifest["strategy_parameters"]
        scoped = manifest["execution_policy"].get("session_scoped")
        if scoped:
            from qrs.deployment.controls.session_inputs import verified_grant
            from qrs.deployment.definition.deployment_registry import Deployments
            from qrs.deployment.definition.manifest import DeploymentManifest

            matched = plan.input_directory == "session-inputs" and deadline == opened
            try:
                grant = verified_grant(
                    Deployments(settings),
                    DeploymentManifest.model_validate(manifest),
                    label,
                    now,
                )
            except FileNotFoundError:
                auth = "missing"
            except ERRORS:
                auth = "unknown"
            else:
                auth = "verified" if matched else "mismatch"
                if matched:
                    # 交易员签发的版本可能早于最后一份同日研究修订。
                    bound = grant["terms"]["revision"]
                    item = next(
                        c
                        for c in checks
                        if c["owner"] == "strategy" and c["name"] == "input"
                    )
                    item.update(
                        state="verified",
                        version=bound["digest"],
                        at=bound["committed_at"],
                    )
                    result["submitted_at"] = bound["committed_at"]
        else:
            matched = not plan.input_directory or (
                revision is not None
                and params["input_revision"] == revision.digest
                and Path(params["input_directory"]).resolve() == directory.resolve()
            )
        checks.append(
            dict(
                owner="operations",
                name="release",
                state="verified" if matched else "mismatch",
                evidence=manifest["release_id"],
            )
        )
        expiry = datetime.fromisoformat(
            manifest["execution_policy"]["authorization_expires_at"]
        )
        result["expires_at"] = expiry.isoformat()
        if scoped:
            result["expires_at"] = min(expiry, closed).isoformat()
            if expiry <= now:
                auth = "expired"
        else:
            auth = (
                "expired"
                if expiry <= now
                else "verified"
                if expiry > opened
                else "blocked"
            )
    except ERRORS:
        auth = "unknown"
        if not any(item["name"] == "release" for item in checks):
            checks.append(dict(owner="operations", name="release", state="unknown"))
    release = next(
        (
            v.get("evidence")
            for v in checks
            if v["name"] == "release" and v["state"] == "verified"
        ),
        None,
    )
    advisory = payment_check(root / "readiness" / label, opened, now, release)
    if advisory:
        checks.append(advisory)
    checks.append(dict(owner="operations", name="authorization", state=auth))
    if plan.services:
        checks.extend(_services(plan, now, services))
    if phase in {"entry", "outside"} and auth == "verified" and matched:
        try:
            progress = _one(
                journal,
                "SELECT recorded_at FROM events WHERE kind='strategy_input' "
                "AND julianday(recorded_at) BETWEEN julianday(?) AND julianday(?) "
                "ORDER BY sequence DESC LIMIT 1",
                (opened.isoformat(), now.isoformat()),
            )
            if progress:
                last = progress["recorded_at"]
                checks.append(
                    dict(
                        owner="strategy",
                        name="activity",
                        at=last,
                        state="verified"
                        if (now - datetime.fromisoformat(last)).total_seconds()
                        <= plan.freshness_seconds
                        else "stale",
                        evidence=str(journal),
                    )
                )
            else:
                checks.append(dict(owner="strategy", name="activity", state="missing"))
        except ERRORS:
            checks.append(dict(owner="strategy", name="activity", state="unknown"))
    health = status["health"]
    observed = status.get("as_of")
    observers = status.get("observers", {})
    required = [
        item for item in (observers or {}).values() if item["state"] != "stopped"
    ]
    for item in required:
        attempt = item.get("attempt", {})
        checks.append(
            dict(
                owner="operations",
                name="observer",
                at=item.get("checked_at"),
                state=item["state"],
                version=item["release"],
                evidence=item["service"],
            )
        )
        if attempt.get("state") in {"waiting", "exhausted"}:
            checks.append(
                dict(
                    owner="operations",
                    name="retry",
                    at=attempt["next_attempt"],
                    state="pending" if attempt["next_attempt"] else "failed",
                    evidence=f"{attempt['attempts']} · {attempt['reason']}",
                )
            )
    if ledger.exists() and _one(
        ledger,
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name='ibkr_execution_reports'",
    ):
        try:
            from qrs.brokers.adapters.ibkr.execution_history import report_coverage

            history = report_coverage(
                ledger,
                now,
                required_start=history_start,
                paper_account=instance.account_digest
                if instance.environment == "paper"
                else None,
            )
            checks.append(
                history or dict(owner="account", name="history", state="missing")
            )
        except ERRORS:
            checks.append(dict(owner="account", name="history", state="unknown"))
    fresh = (
        observed
        and observers is not None
        and all(item["state"] == "verified" for item in required)
        and 0
        <= (now - datetime.fromisoformat(observed)).total_seconds()
        <= plan.freshness_seconds
    )
    checks.append(
        dict(
            owner="account",
            name="observation",
            at=observed,
            state="verified"
            if fresh and health["status"] not in ("offline", "stale")
            else "stale"
            if observed
            else "missing",
        )
    )
    checks.append(
        dict(
            owner="operations",
            name="execution",
            state="verified"
            if status["execution_gate"]["state"] == "armed"
            and status["lifecycle"] == "active"
            else "blocked",
        )
    )
    return result


def _service_rows(settings, name):
    """仅核对声明的交易进程及其部署归属，观察服务不能代替执行进程。"""
    from qrs.ops.configuration import load_config
    from qrs.ops.store import OpsStore

    try:
        specs, db, _ = load_config(
            settings.config_root / "ops/services.yaml", settings=settings
        )
        ids = {
            spec.service_id
            for spec in specs
            if spec.deployment_id == name and not spec.observation_release
        }
        rows = {row["service_id"]: row for row in OpsStore.read(db)}
    except ERRORS:
        ids, rows = set(), {}
    return ids, rows


def _services(plan, now, services):
    """使用本轮开始时的服务快照，显式历史截止仍拒绝晚到的心跳。"""
    ids, rows = services
    for service in plan.services:
        fact = dict(
            owner="operations", name="service", state="unknown", evidence=service
        )
        if service in ids and service in rows:
            row = rows[service]
            at = row.get("last_health_ok_at") or row.get("updated_at")
            if row["actual_state"] != "running":
                fact.update(
                    state="blocked" if row["desired_state"] == "stopped" else "failed"
                )
            elif at:
                age = (now - datetime.fromisoformat(at)).total_seconds()
                fact.update(
                    state="verified" if 0 <= age <= plan.freshness_seconds else "stale",
                    at=at,
                )
        yield fact
