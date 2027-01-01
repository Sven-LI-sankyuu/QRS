"""用独立模拟账本验证跨日停单条件更新，不连接真实券商。"""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from qrs.brokers.accounts.evidence import handoff_version
from qrs.config import Settings
from qrs.deployment.controls.kill_switch import (
    deployment_kill_switch,
    resume_paper_session,
)
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import ResourceBusy


def test_concurrent_pauses_do_not_share_control(tmp_path, monkeypatch):
    """第一户暂停写到一半时，另一户可独立暂停，同户不能抢写或沿用旧授权。"""
    from qrs.deployment.definition import deployment_registry

    settings = Settings(tmp_path, tmp_path / "storage")
    first, second = Deployments(settings), Deployments(settings)
    stamp = datetime.now(UTC)
    for key in ("a", "b"):
        first.create(
            Deployment(
                deployment_id=key,
                name=key,
                environment="paper",
                account_digest=key * 20,
                started_at=stamp,
                baseline_at=stamp,
                currency="USD",
            )
        )
        first.transition(key, "active", "启动")

    def overlap(path, value):
        """在提交控制修订前插入第二个请求，不靠调度顺序或睡眠制造竞争。"""
        if path == first.directory("a") / "control.json":
            with pytest.raises(ResourceBusy):
                second.transition("a", "ended", "同一部署")
            second.transition("b", "paused", "另一户行情过期")
            assert second.control("a")["state"] == "active"
        atomic_json(path, value)

    monkeypatch.setattr(deployment_registry, "atomic_json", overlap)
    first.transition("a", "paused", "第一户行情过期")
    for key in ("a", "b"):
        control = second.control(key)
        assert control["state"] == "paused" and control["revision"] == 3
        with pytest.raises(PermissionError, match="暂停安排已变化"):
            second.transition(key, "active", "过期接续", paused_revision=1)
    duplicate = second.get("a").model_copy(update={"deployment_id": "another"})
    with pytest.raises(ValueError, match="不能重复归属"):
        second.create(duplicate)


@pytest.fixture
def session(tmp_path, request):
    """创建已正常收盘、发布已交接但仍处于停单的模拟部署。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    registry = Deployments(settings)
    stamp = datetime.now(UTC)
    alpaca = getattr(request, "param", None) == "alpaca"
    dep = Deployment(
        deployment_id="demo",
        name="demo",
        environment="paper",
        account_digest=hashlib.sha256(b"sample-paper").hexdigest()[:20]
        if alpaca
        else "a" * 20,
        metadata={"broker_kind": "alpaca"} if alpaca else {},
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
        if alpaca:
            snapshot["account"]["account_id"] = "sample-paper"
            snapshot.update(positions=[], release_id="next")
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


@pytest.mark.parametrize("session", ["alpaca"], indirect=True)
@pytest.mark.parametrize(
    "case", ["ok", "wrong", "digest", "prior", "position", "halt", "stale", "ledger"]
)
def test_alpaca_session(session, case):
    """模拟盘使用券商原号核对身份，拒绝旧发布、余仓和新否决。"""
    registry, switch, guard, path = session
    with sqlite3.connect(switch.database) as db:
        snapshot = json.loads(
            db.execute("select body from broker_observations").fetchone()[0]
        )
        if case == "wrong":
            snapshot["account"]["account_id"] = "other-paper"
        if case == "digest":
            snapshot["account"]["account_id"] = guard["account_digest"]
        if case == "prior":
            snapshot["release_id"] = "yesterday"
        if case == "position":
            snapshot["positions"] = [{"symbol": "A", "quantity": 1}]
        if case == "stale":
            snapshot["account"]["observed_at"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()
        if case in {"ok", "ledger"}:
            db.execute("alter table broker_submissions add column client_id")
            db.execute("create table broker_statement_entries(id,body)")
            start = registry.get("demo").baseline_at
            end = datetime.fromisoformat(guard["observed_at"])
            guard.update(
                history_start=start.isoformat(),
                history_end=end.isoformat(),
                history_version=handoff_version(db, start, end),
            )
            if case == "ledger":
                db.execute("insert into broker_statement_entries values('late','fill')")
        db.execute("update broker_observations set body=?", (json.dumps(snapshot),))
    if case == "halt":
        switch.halt("暂停", operator="operator", explicit=True)
    atomic_json(path, guard)
    if case == "ok":
        resume_paper_session(registry.settings, "demo", path, "test")
        assert switch.status().state == "armed"
        assert registry.control("demo")["state"] == "active"
    else:
        with pytest.raises(PermissionError):
            resume_paper_session(registry.settings, "demo", path, "test")
        assert switch.status().state == "halted"
        assert registry.control("demo")["state"] == "paused"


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


@pytest.mark.parametrize("session", ["alpaca"], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "other",
        "unreviewed",
        "additional",
        "manual",
        "stale",
        "time_only",
        "source_sha256",
        "target_sha256",
        "ticket",
        "failure_sequence",
        "executions",
        "shutdown",
        "source_handoff",
        "target_handoff",
        "operator",
        "no_gap",
        "new_activity",
        "cancel_unknown",
        "position",
        "expired",
    ],
)
def test_reviewed_paper_failure(session, case, monkeypatch):
    """事故核验仅对应指定系统失败，后续人工停单或新故障不得沿用。"""
    from qrs.brokers.contracts import BrokerStatementEntry
    from qrs.deployment.controls.release_handoff import (
        _interrupted_poll,
        interrupted_fill_evidence,
    )
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.deployment.releases import releases
    from qrs.storage.event_journal import EventJournal

    registry, switch, guard, path = session
    folder = registry.directory("demo")
    versions = {}
    for index, name in enumerate(("source", "next"), 1):
        identity = JournalIdentity(
            deployment_id="demo",
            release_id=name,
            strategy_id="sample",
            created_at=datetime.now(UTC),
        )
        versions[name] = EventJournal(identity, folder / "journals" / name)
        atomic_json(
            folder / "releases" / (name + ".json"),
            dict(
                deployment_id="demo",
                release_id=name,
                sha256=str(index) * 64,
                created_at=identity.created_at.isoformat(),
            ),
        )

    def verify(directory, digest):
        """只隔离冻结目录检查，原始账户与事件链仍由正式入口验证。"""
        assert digest == ("1" if directory.name == "source" else "2") * 64
        return dict(release_id=directory.name, deployment_id="demo")

    monkeypatch.setattr(releases, "verify_release", verify)
    source = versions["source"]
    request = dict(
        client_order_id="client",
        order_type="limit",
        side="buy",
        symbol="A",
        quantity="1",
    )
    order = dict(
        order_id="ticket", state="filled", filled_quantity="1", request=request
    )
    source.append(
        "vnpy_checkpoint",
        dict(
            release="source",
            variables=dict(pos_data={"A": 0}),
            instructions=dict(intents={"client": {}}, done={"client": "ticket"}),
            tickets={"ticket": order},
            fills=["deal"] if case == "no_gap" else [],
        ),
    )
    source.append(
        "deployment_input",
        dict(event_id="poll-end", decision=None, quotes=[]),
        "input:poll-end",
    )
    switch.resume(confirm=True, operator="test")
    sequence = switch.sequence() + 1
    switch.halt(
        "strategy_runtime_failed:ValueError"
        if case != "other"
        else "strategy_runtime_failed:OSError"
    )
    failed = switch.status().triggered_at
    switch.halt("strategy_session_stopping")
    switch.halt("strategy_session_finished_requires_review")
    switch.halt("unfinished_strategy_shutdown")
    stop = source.append("vnpy_shutdown", dict(error="ValueError", state="pending"))
    if case == "manual":
        switch.halt("unfinished_strategy_shutdown", operator="user", explicit=True)
    if case == "additional":
        previous = switch.sequence()
        switch.halt("strategy_runtime_failed:OSError")
        assert switch.sequence() == previous + 1
    with sqlite3.connect(switch.database) as db:
        db.execute("alter table broker_submissions add column client_id")
        db.execute("create table broker_statement_entries(id,body)")
        start = registry.get("demo").baseline_at
        row = BrokerStatementEntry(
            entry_id="deal",
            kind="fill",
            symbol="A",
            quantity=1,
            currency="USD",
            price=100,
            cash_amount=-100,
            source="alpaca",
            order_id="ticket",
            client_order_id="client",
            occurred_at=failed,
        )
        db.execute(
            "insert into broker_statement_entries values(?,?)",
            ("deal", row.model_dump_json()),
        )
        if case == "cancel_unknown":
            db.execute("insert into broker_cancellations values(null)")
        stamp = datetime.now(UTC)
        result = dict(
            history_start=start.isoformat(),
            history_end=stamp.isoformat(),
            from_release="source",
            from_journal="source",
            to_release="next",
            source_tip=stop.digest,
            baseline="preserved",
            strategy_state="settled",
            authorization="halted",
            retained_positions={},
            terminal_orders={"client": order},
            account_cash_proof={"fills": ["deal"]},
            unconsumed_inputs={
                "poll-end": _interrupted_poll(source, "poll-end", "source")
            },
        )
        for store in versions.values():
            store.append("settled_release_handoff", result, "settled-handoff:next")
        if case not in {"time_only", "unreviewed"}:
            if case in {"no_gap", "other"}:
                evidence = {}
            else:
                evidence = interrupted_fill_evidence(
                    registry, "demo", "next", db, sequence
                )
            if case in evidence:
                evidence[case] = "changed"
            guard["failure_review"] = dict(
                operator="different" if case == "operator" else "test",
                reason="同一原票逐笔晚到，已经核销",
                evidence=evidence,
            )
        if case == "new_activity":
            versions["next"].append("vnpy_shutdown", dict(state="running"))
        snap = json.loads(
            db.execute("select body from broker_observations").fetchone()[0]
        )
        snap["account"]["observed_at"] = stamp.isoformat()
        if case == "position":
            snap["positions"] = [dict(symbol="A", quantity=1)]
        db.execute(
            "update broker_observations set at=?,body=?",
            (stamp.isoformat(), json.dumps(snap)),
        )
        guard.update(
            history_version=handoff_version(db, start, stamp),
            history_start=start.isoformat(),
            history_end=stamp.isoformat(),
            stop_event=switch.sequence(),
            observed_at=stamp.isoformat(),
            deadline=(stamp + timedelta(seconds=50)).isoformat(),
        )
        if case == "expired":
            guard["deadline"] = stamp.isoformat()
    if case != "unreviewed":
        guard["reviewed_failure_at"] = (
            failed + timedelta(seconds=1) if case == "stale" else failed
        ).isoformat()
    atomic_json(path, guard)
    if case == "ok":
        assert (
            resume_paper_session(registry.settings, "demo", path, "test")["state"]
            == "armed"
        )
        assert registry.control("demo")["state"] == "active"
    else:
        with pytest.raises(PermissionError):
            resume_paper_session(registry.settings, "demo", path, "test")
        assert (
            switch.status().state == "halted"
            and registry.control("demo")["state"] == "paused"
        )


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "decision",
        "exposure",
        "pending",
        "more",
        "orders",
        "protection",
        "earlier",
    ],
)
def test_empty_poll_recovery(tmp_path, case):
    """只允许最后未完成的无动作轮询进入整户结清核验。"""
    from qrs.deployment.controls.release_handoff import _interrupted_poll
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.storage.event_journal import EventJournal

    identity = JournalIdentity(
        deployment_id="demo",
        release_id="day",
        strategy_id="sample",
        created_at=datetime.now(UTC),
    )
    store = EventJournal(identity, tmp_path / "events")
    key = "poll-cut"
    saved = dict(
        release="day",
        variables=dict(pos_data={"A": 1 if case == "exposure" else 0}),
        instructions=dict(
            done={"o": "123"},
            intents={"o": {}, **({"pending": {}} if case == "pending" else {})},
        ),
        tickets={
            "123": dict(
                state="open" if case == "orders" else "filled",
                request=dict(
                    order_type="limit", persistent_protection=case == "protection"
                ),
            )
        },
    )
    if case != "earlier":
        store.append("vnpy_checkpoint", saved)
    store.append(
        "deployment_input",
        dict(event_id=key, quotes=[], decision={} if case == "decision" else None),
        "input:" + key,
    )
    if case == "earlier":
        store.append("vnpy_checkpoint", saved)
    if case == "more":
        store.append("vnpy_submission", dict(client_id="new"))
    store.append("vnpy_shutdown", dict(state="pending", error="ValueError"))
    if case == "ok":
        assert (
            _interrupted_poll(store, key, "day")["disposition"]
            == "aborted_empty_poll_after_account_settlement"
        )
    else:
        with pytest.raises(ValueError):
            _interrupted_poll(store, key, "day")
