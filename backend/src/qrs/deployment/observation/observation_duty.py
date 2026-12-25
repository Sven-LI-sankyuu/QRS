"""从运行安排、冻结清单和账户库派生观察责任，查询与巡检均不启动券商连接。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from yaml import YAMLError

from qrs.io import read_json, read_yaml_cached, sha256_file
from qrs.ops.contracts import ServiceSpec
from qrs.ops.store import OpsStore

from .broker_observation import account_database

ERRORS = (OSError, sqlite3.Error, ValueError, KeyError, TypeError, YAMLError)


def duties(settings, name):
    """只取声明了独立观察发布的服务，不从命令行或名称猜测用途。"""
    path = settings.config_root / "ops/services.yaml"
    if not path.is_file():
        return {}
    specs = [
        ServiceSpec.model_validate(item)
        for item in read_yaml_cached(path)["services"]
        if item.get("deployment_id") == name and item.get("observation_release")
    ]
    if len({s.service_id for s in specs}) != len(specs):
        raise ValueError("观察责任重复")
    if not specs:
        return {}
    from qrs.ops.configuration import load_config

    _, database, _ = load_config(path, settings=settings)
    rows = {r["service_id"]: r for r in OpsStore.read(database)}
    return {s.service_id: (s, rows.get(s.service_id)) for s in specs}


def still_expected(settings, event):
    """在发送前再次确认原观察安排仍然有效，明确停用时静默。"""
    meta = event.payload.metadata
    service = meta.get("observation_service")
    if not service:
        from qrs.notifications.policy import retains_responsibility

        if not event.deployment_id or retains_responsibility(event):
            return True
        control = read_json(
            settings.storage_root / "deployments" / event.deployment_id / "control.json"
        )
        return control["state"] == "active" and control["revision"] == meta.get(
            "control_revision"
        )
    pair = duties(settings, event.deployment_id).get(service)
    if not pair:
        return False
    spec, row = pair
    return spec.observation_release == meta.get("observation_release") and (
        row is None or row["desired_state"] == "running"
    )


def frozen_observer(settings, instance, release):
    """核对登记摘要、冻结观察用途和账户身份，启动器另行校验整个发布包。"""
    root = settings.storage_root / "deployments" / instance.deployment_id
    registered = read_json(root / "releases" / (release + ".json"))
    bundle = root / "frozen" / release
    receipt = read_json(bundle / "release.json")
    path = bundle / "deployment.yaml"
    manifest = read_yaml_cached(path)
    if (
        any(
            r["deployment_id"] != instance.deployment_id or r["release_id"] != release
            for r in (registered, receipt, manifest)
        )
        or sha256_file(bundle / "release.json") != registered["sha256"]
        or sha256_file(path) != receipt["files"]["deployment.yaml"]
        or manifest["environment"] != instance.environment
        or manifest["account_digest"] != instance.account_digest
        or manifest.get("strategy_id") != instance.strategy_id
        or manifest.get("observation_only") is not True
        or manifest["execution_policy"]["allow_order_submission"] is not False
        or registered["execution_policy"]["allow_order_submission"] is not False
    ):
        raise ValueError("观察发布身份或权限不符")
    return registered["sha256"]


def snapshot(settings, instance, release, *, pid=None, evidence=None):
    """读取最后一份指定发布的整户记录，其他发布不能代替本次观察。"""
    path = account_database(settings, instance)
    if not path.exists():
        return None
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        row = db.execute(
            "SELECT at,body FROM broker_observations "
            "WHERE json_extract(body,'$.release_id')=? ORDER BY rowid DESC LIMIT 1",
            (release,),
        ).fetchone()
    if not row:
        return None
    body = json.loads(row[1])
    if (
        body["positions_complete"] is not True
        or datetime.fromisoformat(body["account"]["observed_at"])
        != datetime.fromisoformat(row[0])
        or not isinstance(body["open_orders"], list)
        or not isinstance(body["positions"], list)
    ):
        raise ValueError("整户快照不完整")
    if pid is not None and body.get("observer_pid") != pid:
        if evidence is not None:
            evidence["last_complete_at"] = row[0]
        return None
    return row[0]


def observations(settings, instance, now=None):
    """按服务返回可确认的故障、正常、受控停用或证据中断。"""
    result = {}
    for service, (spec, row) in duties(settings, instance.deployment_id).items():
        release = spec.observation_release
        item = result[service] = dict(service=service, release=release, state="unknown")
        if not row:
            item.update(reason="服务运行记录缺失")
            continue
        item.update(
            checked_at=row["last_health_ok_at"],
            started_at=row["started_at"],
            process=row["actual_state"],
        )
        if row["desired_state"] == "stopped":
            item.update(state="stopped")
            continue
        try:
            item["digest"] = frozen_observer(settings, instance, release)
            at = item["at"] = snapshot(
                settings, instance, release, pid=row.get("pid"), evidence=item
            )
            started = (
                datetime.fromisoformat(row["started_at"]) if row["started_at"] else None
            )
            attempt = None
            if settings is not None:
                path = (
                    settings.storage_root
                    / "deployments"
                    / instance.deployment_id
                    / "observation-attempts"
                    / (release + ".json")
                )
                if path.exists():
                    attempt = read_json(path)
                    if not isinstance(attempt, dict):
                        raise ValueError("观察尝试记录格式无效")
            # 读取期间可能刚发布新快照或重试记录，现场时间要覆盖本轮读取。
            checked = now if now is not None else datetime.now(UTC)
            if (
                attempt is not None
                and started
                and started <= datetime.fromisoformat(attempt["at"]) <= checked
            ):
                item["attempt"] = attempt
            grace = (
                started
                and 0
                <= (checked - started).total_seconds()
                < spec.healthcheck.startup_seconds
            )
            seen = datetime.fromisoformat(at) if at else None
            heartbeat = (
                datetime.fromisoformat(row["last_health_ok_at"])
                if row["last_health_ok_at"]
                else None
            )
            if row["actual_state"] not in {"running", "starting"}:
                item.update(
                    state="failed",
                    reason=row["last_error_summary"] or "要求持续观察的进程已退出",
                )
            elif item.get("attempt", {}).get("state") in ("waiting", "exhausted"):
                item.update(state="failed", reason="账户读取中断")
            elif (
                row["actual_state"] == "running"
                and started
                and heartbeat
                and seen
                and started <= heartbeat <= checked
                and started <= seen <= checked
                and (checked - heartbeat).total_seconds()
                <= spec.healthcheck.max_age_seconds
                and (checked - seen).total_seconds() < 45
            ):
                item.update(state="verified")
            elif grace:
                item.update(state="pending", reason="等待本次启动后的完整快照")
            elif (
                not at
                and item.get("last_complete_at")
                and started
                and (
                    started
                    <= datetime.fromisoformat(item["last_complete_at"])
                    <= checked
                    and (
                        checked - datetime.fromisoformat(item["last_complete_at"])
                    ).total_seconds()
                    < 45
                )
            ):
                item.update(state="unknown", reason="完整快照无法归属到本次观察进程")
            else:
                item.update(
                    state="stale",
                    reason="观察进程或完整账户快照已过期" if at else "未见首次完整快照",
                )
        except ERRORS:
            item.update(reason="观察发布或账户记录无法核验")
    return result


def verify_instruments(session, monotonic):
    """在账户轮次之间分批核对冻结名单，跨连接丢弃未完成批次，完整后一次发布。"""
    from qrs.deployment.query.readiness import Schedule, session_times
    from qrs.storage.atomic import atomic_json

    config = session.manifest
    path = (
        session.settings.config_root / "deployments" / (config.deployment_id + ".yaml")
    )
    if not path.exists():
        return
    schedule = Schedule.model_validate(read_yaml_cached(path))
    if (
        not schedule.instrument_check_minutes_before
        or not config.symbols
        or not callable(getattr(session.broker, "verify_observation_instrument", None))
    ):
        return
    now = session.clock.now()
    times = session_times(schedule, now)
    if (
        not times
        or not 0
        < (times[2] - now).total_seconds()
        <= schedule.instrument_check_minutes_before * 60
        or times[0] in schedule.rest
    ):
        return
    target = (
        session.registry.directory(config.deployment_id)
        / "readiness"
        / times[0]
        / ("instruments-" + config.release_id + ".json")
    )
    if target.exists():
        return
    if not session._retry_allowed():
        return
    batch = getattr(session, "_instrument_batch", None)
    if not batch or batch["session"] != times[0]:
        batch = session._instrument_batch = dict(
            session=times[0],
            at=now.isoformat(),
            account_digest=config.account_digest,
            environment=config.environment,
            release_id=config.release_id,
            verified=[],
            failures=[],
            order_submission=False,
        )
    rows = batch["verified"]
    start = monotonic()
    for symbol in config.symbols[len(rows) : len(rows) + 8]:
        try:
            instrument = session.broker.verify_observation_instrument(symbol)
        except (TimeoutError, RuntimeError, ValueError) as error:
            batch["failures"].append(dict(symbol=symbol, error=type(error).__name__))
            atomic_json(target, batch)
            return
        rows.append(instrument.model_dump(mode="json"))
        if monotonic() - start >= 4:
            break
    if len(rows) == len(config.symbols):
        batch["completed_at"] = session.clock.now().isoformat()
        atomic_json(target, batch)
