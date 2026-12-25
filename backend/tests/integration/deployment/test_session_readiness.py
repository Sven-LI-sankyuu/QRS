"""用有日包和无日包两类部署核对时段、真实发布绑定及独立阻断。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from qrs.config import Settings
from qrs.deployment.query.readiness import Schedule, readiness, session_times
from qrs.deployment.releases.input_revisions import publish_input_revision
from qrs.io import sha256_file, write_json


def test_exchange_and_continuous():
    """早收、休市、分钟周期与跨夜使用各自的日历。"""
    now = datetime(2026, 11, 27, 16, tzinfo=UTC)
    plan = Schedule(calendar="XNYS", entry_minutes=400)
    session, prior, opened, closed = session_times(plan, now)
    assert (session, prior) == ("2026-11-27", "2026-11-25")
    assert closed - opened == timedelta(hours=3, minutes=30)
    assert session_times(plan, now - timedelta(days=1)) is None
    plan = Schedule(calendar="UTC", cycle_minutes=15, entry_minutes=5)
    assert session_times(plan, now)[-1] == now + timedelta(minutes=15)
    night = Schedule(calendar="CMES", entry_minutes=60)
    assert (
        session_times(night, datetime(2026, 12, 13, 23, 30, tzinfo=UTC))[0]
        == "2026-12-14"
    )


def test_scheduled_feed_warmup_only_checks_declared_inputs(tmp_path, monkeypatch):
    """相同时段的依赖只读一次，坏清单不阻塞其他依赖，预读不创建运行目录。"""
    from qrs.deployment.query import readiness as module

    settings = Settings(tmp_path, tmp_path / "storage")
    first, second, other = [
        SimpleNamespace(deployment_id=name, calendar="UTC")
        for name in ("first", "second", "other")
    ]
    plan = Schedule(
        calendar="UTC", cycle_minutes=1440, entry_minutes=60, feeds=["broken", "ok"]
    )
    for instance in (first, second):
        write_json(
            settings.config_root / "deployments" / (instance.deployment_id + ".yaml"),
            plan.model_dump(),
        )
    seen = []

    def check_feed(settings, feed, prior, now):
        """模拟第一份原件不可读。"""
        assert prior == session_times(plan, now)[1]
        seen.append(feed)
        if feed == "broken":
            raise ValueError("bad evidence")
        return dict(state="verified")

    monkeypatch.setattr(module, "_feed", check_feed)
    module.warm_scheduled_feeds(settings, [first, second, other])
    assert seen == ["broken", "ok"]
    assert not settings.storage_root.exists()


def test_readiness_is_local_and_does_not_authorize(tmp_path):
    """观察正常、执行受阻、发布错绑和旧授权并存，查询不写入临时目录。"""
    now = datetime.now(UTC)
    settings = Settings(tmp_path, tmp_path / "storage")
    dep = SimpleNamespace(
        deployment_id="sample",
        strategy_id="fixture",
        calendar="UTC",
        environment="paper",
        account_digest="a" * 20,
    )
    status = dict(
        health=dict(status="ok", observer_updated_at=now.isoformat()),
        lifecycle="paused",
        execution_gate=dict(state="blocked"),
    )
    assert readiness(settings, dep, status, now) is None
    config = settings.config_root / "deployments/sample.yaml"
    plan = Schedule(
        calendar="UTC",
        cycle_minutes=1440,
        entry_minutes=60,
        input_directory="inputs",
        stages=["prepare"],
        feeds=["upstream"],
    )
    write_json(config, plan.model_dump())
    assert readiness(settings, dep, status, now)["checks"][0]["state"] == "missing"
    assert not settings.storage_root.exists()
    root = settings.storage_root / "deployments" / "sample"
    ledger = (
        settings.storage_root
        / "broker_trading/paper"
        / dep.account_digest
        / "state.sqlite3"
    )
    ledger.parent.mkdir(parents=True)
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE active_sender(id,deployment,release,journal)")
        db.execute("INSERT INTO active_sender VALUES(1,'sample','run','run')")
    clock = now + timedelta(days=1)
    session, prior, opened, _ = session_times(plan, clock)
    source = tmp_path / "source"
    source.write_text("a")
    row = publish_input_revision(
        root / "inputs",
        strategy_id="fixture",
        source_revision="one",
        available_at=now,
        symbols=["A"],
        inputs={"source": source},
        publish_before=opened,
    )
    bundle = root / "release_bundles/run"
    identity = dict(deployment_id="sample", release_id="run")
    write_json(
        bundle / "deployment.yaml",
        dict(
            **identity,
            strategy_id="fixture",
            environment="paper",
            account_digest=dep.account_digest,
            strategy_parameters=dict(
                input_revision="old", input_directory=str(root / "inputs")
            ),
            execution_policy=dict(
                allow_order_submission=True, authorization_expires_at=now.isoformat()
            ),
        ),
    )
    write_json(
        bundle / "release.json",
        dict(
            **identity,
            files={"deployment.yaml": sha256_file(bundle / "deployment.yaml")},
        ),
    )
    write_json(
        root / "releases/run.json",
        dict(**identity, sha256=sha256_file(bundle / "release.json")),
    )
    with sqlite3.connect(settings.storage_root / "data_ops.db") as db:
        db.execute(
            "CREATE TABLE data_runs(pipeline_id,target_date,"
            "started_at,finished_at,state,run_id)"
        )
        db.execute(
            "INSERT INTO data_runs VALUES('upstream',?,?,?,'failed','first')",
            (prior, now.isoformat(), now.isoformat()),
        )
    status["health"]["observer_updated_at"] = clock.isoformat()
    assert (
        next(
            c
            for c in readiness(settings, dep, status, clock)["checks"]
            if c["name"] == "observation"
        )["state"]
        == "missing"
    )
    status["as_of"] = clock.isoformat()
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    result = readiness(settings, dep, status, clock)
    assert result["submitted_at"] == row.committed_at.isoformat()
    checks = {c["name"]: c["state"] for c in result["checks"]}
    assert checks == dict(
        upstream="failed",
        prepare="missing",
        input="verified",
        release="mismatch",
        authorization="expired",
        execution="blocked",
        observation="verified",
    )
    assert before == {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    write_json(config, plan.model_dump() | dict(rest=[session], alerts=True))
    result = readiness(settings, dep, status, clock)
    assert result["phase"] == "rest" and not result["alerts"]


def test_closed_gap_and_restart(tmp_path):
    """休市保留新鲜账户及下一次早收时段，后到报表不得跨过周末缺口。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    dep = SimpleNamespace(
        deployment_id="sample",
        strategy_id="fixture",
        calendar="XNYS",
        environment="paper",
        account_digest="b" * 20,
    )
    now = datetime(2026, 11, 26, 16, tzinfo=UTC)
    config = settings.config_root / "deployments/sample.yaml"
    write_json(
        config,
        Schedule(
            calendar="XNYS", entry_minutes=400, alerts=True, stages=["prepare"]
        ).model_dump(),
    )
    status = dict(
        health=dict(status="ok"),
        lifecycle="paused",
        as_of=now.isoformat(),
        execution_gate=dict(state="blocked"),
    )
    ledger = (
        settings.storage_root
        / "broker_trading/paper"
        / dep.account_digest
        / "state.sqlite3"
    )
    ledger.parent.mkdir(parents=True)
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE ibkr_execution_reports(start,end,zone)")
        for left, right in ((20, 21), (23, 26), (23, 26)):
            db.execute(
                "INSERT INTO ibkr_execution_reports VALUES(?,?,'America/New_York')",
                (f"2026-11-{left}T05:00:00Z", f"2026-11-{right}T05:00:00Z"),
            )
    report = readiness(settings, dep, status, now)
    assert report["phase"] == "closed" and not report["alerts"]
    assert report["session"] == "2026-11-27" and report["entry_end"].startswith(
        "2026-11-27T18:"
    )
    checks = {r["name"]: r for r in report["checks"]}
    assert checks["observation"]["state"] == "verified"
    assert (
        checks["history"]["state"] == "missing"
        and "2026-11-21" in checks["history"]["at"]
    )
    assert checks["execution"]["state"] == "blocked"
    with sqlite3.connect(ledger) as db:
        db.execute(
            "INSERT INTO ibkr_execution_reports VALUES(?,?,?)",
            ("2026-11-21T05:00:00Z", "2026-11-23T05:00:00Z", "America/New_York"),
        )
    write_json(
        settings.storage_root / "deployments/sample/readiness/2026-11-27/prepare.json",
        dict(
            session="2026-11-27",
            at=now.isoformat(),
            stage="prepare",
            state="failed",
            feeds={},
        ),
    )
    checks = {r["name"]: r for r in readiness(settings, dep, status, now)["checks"]}
    assert (
        checks["history"]["state"] == "verified"
        and checks["prepare"]["state"] == "failed"
    )


def test_service_snapshot_respects_explicit_cutoff():
    """当前服务核验只使用截止时已知心跳，不接受未来时刻。"""
    from qrs.deployment.query.readiness import _services

    clock = datetime.now(UTC)
    plan = SimpleNamespace(services=["engine"], freshness_seconds=20)
    row = dict(actual_state="running", last_health_ok_at=clock.isoformat())
    states = ({"engine"}, {"engine": row})
    for offset, expected in [(-1, "stale"), (0, "verified"), (21, "stale")]:
        (item,) = _services(plan, clock + timedelta(seconds=offset), states)
        assert item["state"] == expected
