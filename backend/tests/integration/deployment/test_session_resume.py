"""用独立模拟账本验证跨日停单条件更新，不连接真实券商。"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from qrs.config import Settings
from qrs.deployment.controls.kill_switch import (
    deployment_kill_switch,
    resume_paper_session,
)
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.storage.atomic import atomic_json


@pytest.fixture
def session(tmp_path):
    """创建已正常收盘、发布已交接但仍处于停单的模拟部署。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    registry = Deployments(settings)
    stamp = datetime.now(UTC)
    dep = Deployment(
        deployment_id="demo",
        name="demo",
        environment="paper",
        account_digest="a" * 20,
        started_at=stamp - timedelta(days=1),
        baseline_at=stamp - timedelta(days=1),
        currency="USD",
    )
    registry.create(dep)
    registry.transition("demo", "active", "昨日")
    paused = registry.transition("demo", "paused", "收盘")
    atomic_json(
        registry.directory("demo") / "releases/next.json",
        dict(deployment_id="demo", release_id="next", created_at=stamp.isoformat()),
    )
    switch = deployment_kill_switch(settings, "demo")
    switch.resume(confirm=True, operator="sample")
    switch.halt("strategy_session_stopping")
    with sqlite3.connect(switch.database) as db:
        db.execute("create table broker_submissions(result)")
        db.execute("create table broker_cancellations(result)")
        db.execute("create table broker_observations(at,body)")
        snapshot = dict(
            positions_complete=True,
            open_orders=[],
            account=dict(account_id=dep.account_digest, observed_at=stamp.isoformat()),
        )
        db.execute(
            "insert into broker_observations values(?,?)",
            (stamp.isoformat(), json.dumps(snapshot)),
        )
        db.execute("create table active_sender(id, deployment,release,journal)")
        db.execute("insert into active_sender values(1,'demo','next','next')")
    guard = dict(
        deployment="demo",
        account_digest=dep.account_digest,
        release="next",
        revision=paused["revision"],
        stop_event=2,
        observed_at=stamp.isoformat(),
        deadline=(stamp + timedelta(seconds=59)).isoformat(),
    )
    return registry, switch, guard, tmp_path / "guard.json"


def test_once(session):
    """只放行一次，旧凭证不能重放到新会话。"""
    registry, switch, guard, path = session
    atomic_json(path, guard)
    result = resume_paper_session(registry.settings, "demo", path, "test")
    assert result["state"] == switch.status().state == "armed"
    assert registry.control("demo")["state"] == "active"
    switch.halt("strategy_session_stopping")
    registry.transition("demo", "paused", "次日")
    with pytest.raises(PermissionError):
        resume_paper_session(registry.settings, "demo", path, "test")
    assert switch.status().state == "halted"


@pytest.mark.parametrize(
    "case",
    [
        "second_halt",
        "risk",
        "pause",
        "sender",
        "new_order",
        "snapshot",
        "stop_event",
        "revision",
        "account",
        "expired",
        "future",
        "long",
        "live",
    ],
)
def test_veto(session, case):
    """凭证签发后的任一人工决定、风险或身份变化均阻止放行。"""
    registry, switch, guard, path = session
    if case == "second_halt":
        switch.halt("人工停止", operator="tester", explicit=True)
    elif case == "risk":
        switch.halt("risk", "daily_loss_limit")
    elif case == "pause":
        registry.transition("demo", "paused", "继续停单")
    elif case in ("new_order", "snapshot"):
        with sqlite3.connect(switch.database) as db:
            if case == "snapshot":
                db.execute("delete from broker_observations")
            else:
                db.execute("insert into broker_submissions values(NULL)")
    elif case == "sender":
        with sqlite3.connect(switch.database) as db:
            db.execute("update active_sender set journal='other'")
    elif case in ("stop_event", "revision"):
        guard[case] += 1
    elif case == "account":
        guard["account_digest"] = "b" * 20
    elif case == "live":
        dep = registry.get("demo").model_dump(mode="json")
        atomic_json(
            registry.directory("demo") / "deployment.json",
            dict(dep, environment="live", strategy_id="registered"),
        )
    else:
        t = datetime.now(UTC) + timedelta(
            seconds={"expired": -90, "future": 30, "long": 0}[case]
        )
        guard.update(
            observed_at=t.isoformat(),
            deadline=(t + timedelta(seconds=70 if case == "long" else 30)).isoformat(),
        )
    atomic_json(path, guard)
    with pytest.raises(PermissionError):
        resume_paper_session(registry.settings, "demo", path, "test")
    assert switch.status().state == "halted"
    assert switch.status().reason == "strategy_session_stopping"
    assert registry.control("demo")["state"] == "paused"


@pytest.mark.parametrize(
    "veto", [None, "manual", "risk", "same_reason", "failure", "gap"]
)
def test_close_audit_suffix(session, veto):
    """凭证覆盖完整尾部，只允许同一轮系统收尾，不能掩盖中途的任何否决。"""
    registry, switch, guard, path = session
    finish = "strategy_session_finished_requires_review"
    if veto == "manual":
        switch.halt("暂停", operator="operator", explicit=True)
    if veto == "same_reason":
        switch.halt(finish, explicit=True)
    if veto == "risk":
        switch.halt(finish, trigger_source="daily_loss_limit")
    if veto == "failure":
        switch.halt("strategy_runtime_failed:RuntimeError")
    switch.halt(finish)
    if veto == "gap":
        with sqlite3.connect(switch.database) as db:
            db.execute("DELETE FROM deployment_kill_switch_events WHERE sequence=1")
    guard["stop_event"] = switch.sequence()
    atomic_json(path, guard)
    if veto:
        with pytest.raises((PermissionError, ValueError)):
            resume_paper_session(registry.settings, "demo", path, "test")
        assert registry.control("demo")["state"] == "paused"
        assert switch.status().state == "halted"
    else:
        assert (
            resume_paper_session(registry.settings, "demo", path, "test")["state"]
            == "armed"
        )
