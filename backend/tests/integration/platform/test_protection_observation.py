"""从只读监测入口复现写入或消费中断。合成账户、逐笔和检查点各自有独立进度。"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Record

import pytest

from qrs.brokers.contracts import (
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerStatementEntry,
)
from qrs.deployment.controls import controls
from qrs.deployment.definition import manifest
from qrs.deployment.observation.health_probe import account_responsibility


@pytest.fixture
def sample(tmp_path, monkeypatch):
    """已登记条件买单，最新决策尚未看到逐笔，独立账户已经落账。"""
    now = datetime.now(UTC)
    cfg = Record(metadata={}, deployment_id="demo", account_digest="paper")
    state = Record(instance=cfg, clock=now, path=tmp_path / "account.db")
    req = BrokerOrderRequest(
        client_order_id="buy",
        symbol="ABC",
        side="buy",
        quantity=18,
        order_type="limit",
        limit_price=100,
        condition=dict(
            identity="c",
            eligible_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=1),
            minimum_ask=99,
            symbol="ABC",
            protective_stop=95,
        ),
    )
    fill = BrokerStatementEntry(
        entry_id="abc",
        kind="fill",
        client_order_id="buy",
        order_id="ticket",
        source="sim",
        symbol="ABC",
        quantity=7,
        price=100,
        occurred_at=now,
        currency="USD",
        cash_amount=-700,
    )
    state.req = req
    state.fill = fill
    prior = Record(sequence=1, recorded_at=now, payload=dict(state="running"))
    complete = Record(sequence=2, payload=dict(protection=[]))
    actions = dict(
        intents=dict(buy=dict(**req.model_dump(mode="json"), action="submit")),
        done={},
        retired=[],
    )
    state.cp = dict(
        release="candidate",
        instructions=actions,
        fills=[],
        tickets={},
        fill_progress={},
    )
    state.events = dict(
        vnpy_checkpoint=Record(sequence=3, payload=state.cp),
        vnpy_shutdown=prior,
        deployment_complete=complete,
    )
    state.journal = Record(
        latest_event=state.events.get, run_directory=tmp_path / "journals" / "candidate"
    )
    monkeypatch.setattr(controls, "account_database", lambda *_: state.path)
    monkeypatch.setattr(controls, "_active_journal", lambda *_: state.journal)
    active = Record(
        release_id="candidate",
        deployment_id="demo",
        account_digest="paper",
        execution_policy=Record(
            protection_recheck_seconds=45, protection_expires_at=None
        ),
    )
    monkeypatch.setattr(manifest, "load_deployment_manifest", lambda *_: active)
    with closing(sqlite3.connect(state.path)) as db, db:
        db.executescript("""
        CREATE TABLE active_sender(id,deployment,journal);
        INSERT INTO active_sender VALUES(1,'demo','candidate');
        CREATE TABLE broker_submissions(client_id PRIMARY KEY,request,result);
        CREATE TABLE broker_statement_entries(id PRIMARY KEY,body,recorded_at);
        CREATE TABLE deployment_kill_switches(scope,body);
        INSERT INTO deployment_kill_switches VALUES('account','{"state":"halted"}');
        """)
        db.execute(
            "INSERT INTO broker_submissions VALUES(?,?,?)",
            (
                "buy",
                req.model_dump_json(),
                BrokerOrderStatus(
                    order_id="ticket", state="open", request=req
                ).model_dump_json(),
            ),
        )
        db.execute(
            "INSERT INTO broker_statement_entries VALUES(?,?,?)",
            ("abc", fill.model_dump_json(), now.isoformat()),
        )
    return state


def inspect(sample, prior=None):
    """交给原巡检入口，确认读前读后数据库文件没有变化。"""
    before = sample.path.read_bytes()
    _, issues, checked, errors = controls.account_evidence(
        None, sample.instance, None, prior or {}
    )
    assert sample.path.read_bytes() == before
    return {i["code"]: i for i in issues}, checked, errors


@pytest.mark.parametrize(
    "case",
    [
        "halt",
        "failed",
        "unknown",
        "in_flight",
        "past_due",
        "wrong_ticket",
        "retired",
        "consumed",
        "earlier",
        "old",
        "missing_statement",
        "changed",
    ],
)
def test_unread_fill(sample, case):
    """检查点前崩溃立即给出数量，排除普通在途、非本票及已消费的成交。"""
    cp = sample.cp
    with closing(sqlite3.connect(sample.path)) as db, db:
        if case in {"failed", "in_flight", "past_due"}:
            db.execute("UPDATE deployment_kill_switches SET body='{}'")
        if case == "failed":
            sample.events["vnpy_shutdown"].payload = dict(
                state="pending", error="interrupted"
            )
        elif case == "unknown":
            db.execute("UPDATE broker_submissions SET result=NULL")
        elif case == "past_due":
            at = sample.clock - timedelta(seconds=48)
            db.execute(
                "UPDATE broker_statement_entries SET recorded_at=?,body=?",
                (
                    at.isoformat(),
                    sample.fill.model_copy(
                        update=dict(occurred_at=at)
                    ).model_dump_json(),
                ),
            )
        elif case == "wrong_ticket":
            db.execute(
                "UPDATE broker_statement_entries SET body=?",
                (
                    sample.fill.model_copy(
                        update=dict(order_id="other")
                    ).model_dump_json(),
                ),
            )
        elif case == "retired":
            cp["instructions"]["retired"] = ["buy"]
            db.execute("DELETE FROM broker_submissions")
            db.execute("DELETE FROM broker_statement_entries")
        elif case == "consumed":
            cp["fills"] = ["abc"]
        elif case == "earlier":
            db.execute(
                "UPDATE broker_statement_entries SET body=?",
                (
                    sample.fill.model_copy(
                        update=dict(client_order_id="unrelated")
                    ).model_dump_json(),
                ),
            )
        elif case == "old":
            cp.pop("fill_progress")
        elif case == "missing_statement":
            db.execute("DROP TABLE broker_statement_entries")
        elif case == "changed":

            def moving(kind):
                """模拟巡检期间策略已推进。"""
                row = sample.events.get(kind)
                if kind == "vnpy_checkpoint":
                    sample.events[kind] = Record(sequence=row.sequence + 1, payload=cp)
                return row

            sample.journal.latest_event = moving
    issues, checked, errors = inspect(sample)
    if case in {"wrong_ticket", "missing_statement"}:
        assert "protection_missing" in errors and "protection_missing" not in checked
        return
    assert not errors
    if case in {"earlier", "retired", "consumed", "in_flight", "changed"}:
        assert not issues and ("protection_missing" in checked) == (
            case not in {"in_flight", "changed"}
        )
        return
    item = issues["protection_missing"]
    assert account_responsibility(item, sample.clock)
    assert ("submission_unknown" in issues) == (case == "unknown")
    (row,) = item["evidence"]["pending"]
    assert row["quantity"] == "7" and row["symbol"] == "ABC" and row["stop"] == "95"
    assert (
        row["stage"] == "unconsumed_fill"
        and row["age_seconds"] >= 0
        and "abc" not in item["message"]
    )
    previous = {"runtime:protection_missing:L0": {"issues": [item]}}
    with closing(sqlite3.connect(sample.path)) as db, db:
        db.execute("DELETE FROM broker_statement_entries")
    _, checked, errors = inspect(sample, previous)
    assert "protection_missing" in errors and "protection_missing" not in checked
    cp["fills"] = ["abc"]
    _, checked, errors = inspect(sample, previous)
    assert not errors
    if case != "failed":
        assert "protection_missing" in checked


@pytest.mark.parametrize(
    "case",
    [
        "unknown",
        "accepted",
        "rejected",
        "written_later",
        "increase",
        "consumed",
        "wrong_original",
        "expired",
    ],
)
def test_shrink_before_checkpoint(sample, case):
    """原票可能已缩量时保留释放份额的核查责任，不能把恢复保护或未发缩量当成已卖。"""
    cp = sample.cp
    cp["fills"] = ["abc"]
    request = BrokerOrderRequest(
        client_order_id="change",
        symbol="ABC",
        side="sell",
        quantity=10 if case == "increase" else 5,
        order_type="stop",
        stop_price="96",
        time_in_force="gtc",
        reduce_only=True,
        replaces_order_id="other" if case == "wrong_original" else "ticket-old",
        original_client_id="root",
    )
    actions = cp["instructions"]
    actions["intents"]["change"] = dict(
        **request.model_dump(mode="json"),
        action="replace",
        target_client_order_id="root",
        effective_at=(sample.clock - timedelta(seconds=5)).isoformat(),
        expires_at=(
            sample.clock + timedelta(seconds=-1 if case == "expired" else 30)
        ).isoformat(),
    )
    actions["done"]["root"] = "ticket-old"
    cp["tickets"]["ticket-old"] = dict(
        order_id="ticket-old", request=dict(quantity="7")
    )
    receipt = BrokerOrderStatus(
        order_id="ticket-old",
        request=request,
        state="rejected" if case == "rejected" else "open",
    )
    if case == "consumed":
        actions["done"]["change"] = "ticket-old"
    if case != "written_later":
        with closing(sqlite3.connect(sample.path)) as db, db:
            if case == "expired":
                db.execute("UPDATE deployment_kill_switches SET body='{}'")
            db.execute(
                "INSERT INTO broker_submissions VALUES(?,?,?)",
                (
                    "change",
                    request.model_dump_json(),
                    None if case == "unknown" else receipt.model_dump_json(),
                ),
            )
    issues, checked, errors = inspect(sample)
    if case == "wrong_original":
        assert "protection_missing" in errors and "protection_missing" not in checked
        return
    assert not errors
    if case in {"increase", "written_later", "rejected", "consumed"}:
        assert not issues and "protection_missing" in checked
        return
    (row,) = issues["protection_missing"]["evidence"]["pending"]
    assert row["stage"] == "unconfirmed_stop_decrease" and row["quantity"] == "2"
    assert ("submission_unknown" in issues) == (case == "unknown")


def test_halt_during_stop_grace(sample):
    """刚停单时不能沿用正常运行的保护提交宽限。"""
    sample.cp["fills"] = ["abc"]
    at = sample.clock.isoformat()
    active = dict(
        symbol="ABC",
        owned="7",
        covered="0",
        confirmed=False,
        missing="7",
        share_seconds="0",
        since=at,
        as_of=at,
        submit_before=(sample.clock + timedelta(seconds=30)).isoformat(),
    )
    sample.events["protection_state"] = Record(
        sequence=4,
        payload=dict(active=dict(ABC=active), coverage=[active]),
        recorded_at=sample.clock,
    )
    issues, _, errors = inspect(sample)
    assert (
        not errors
        and issues["protection_gap"]["evidence"]["exposure"]["ABC"]["missing"] == "7"
    )
    with closing(sqlite3.connect(sample.path)) as db, db:
        db.execute("UPDATE deployment_kill_switches SET body='{}'")
    issues, checked, errors = inspect(sample)
    assert not errors and not issues and "protection_gap" not in checked
