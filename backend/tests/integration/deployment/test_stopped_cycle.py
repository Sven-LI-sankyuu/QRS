"""模拟收尾交接的单次领取、停单审计链、幂等核销和连接证据，不接触真实账户。"""

import fcntl
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from qrs.brokers.risk.stop import KillSwitchStore, control_chain
from qrs.deployment.controls.stopped_activation import Review, guard_review, record_once
from qrs.deployment.controls.stopped_orders import check_controls, retained_positions
from qrs.deployment.controls.stopped_session import (
    Closeout,
    closing_history,
    released_task,
)
from qrs.deployment.controls.strategy_handoff import digest
from qrs.deployment.controls.strategy_transfer import verify_activation
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import publish_json, sha256_file
from qrs.storage.event_journal import EventJournal


def task(tmp_path):
    """合成已核准时段和唯一原任务，票号与原账户无关。"""
    program, lock, claim = (tmp_path / key for key in ("program.py", "lock", "claim"))
    program.write_text('"""合成原任务。"""\n')
    lock.touch()
    now = datetime.now(UTC)
    plan = Closeout(
        release="prior",
        task_pid=99999999,
        task_lock=lock,
        task_receipt=claim,
        task_program=program,
        client="exit",
        entry="5:1",
        blocked="never",
        quantity=10,
        symbol="A",
        market_client=12,
        input_revision="a" * 64,
        takeover_before=now + timedelta(minutes=10),
        failure_reason="overlap",
        reviewed_by="tester",
        close_receipt=tmp_path / "receipt",
    )
    prep = dict(
        request=plan.model_dump(mode="json"),
        task=dict(
            program=sha256_file(program), lock=[lock.stat().st_dev, lock.stat().st_ino]
        ),
        terms=dict(
            opened=(now - timedelta(minutes=1)).isoformat(),
            revision=dict(digest="a" * 64),
        ),
        takeover_before=plan.takeover_before.isoformat(),
        source_tip="b" * 64,
        closing_events=["unfinished_strategy_shutdown"],
        positions=dict(A="10", R="100"),
        cash=dict(USD="10000.0000", HKD="500.0000"),
    )
    return now, plan, prep


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "running",
        "lost",
        "lock",
        "expired",
        "swapped",
        "before",
        "wrong",
        "late",
        "changed",
    ],
)
def test_origin_and_review(tmp_path, fault):
    """原任务运行、未领取、已领仍持锁、审批超时及原件不符都不得接续。"""
    now, plan, prep = task(tmp_path)
    claim = dict(client="exit", at=(now - timedelta(seconds=2)).isoformat())
    if fault == "running":
        prep["request"]["task_pid"] = os.getpid()
    if fault == "lost":
        with pytest.raises(FileNotFoundError), released_task(prep):
            pytest.fail("无领取记录")
        return
    if fault == "expired":
        prep["request"]["takeover_before"] = now.isoformat()
    if fault == "before":
        claim["at"] = (now - timedelta(days=1)).isoformat()
    if fault == "wrong":
        claim["client"] = "other"
    publish_json(plan.task_receipt, claim)
    if fault == "swapped":
        plan.task_program.write_text("changed")
    approval = dict(preparation=prep)
    review = Review(
        pid=2,
        ticket="5:2",
        client="exit",
        prepared=digest(approval),
        claim=sha256_file(plan.task_receipt),
        reviewed_at=now,
    )
    if fault == "changed":
        approval["changed"] = True
    with plan.task_lock.open("rb") as handle:
        if fault == "lock":
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def verify():
            """原任务与领取身份在同一处置锁下核验。"""
            with released_task(prep) as claimed:
                at = now + timedelta(seconds=60 if fault == "late" else 0)
                return guard_review(
                    dict(cycle=approval, terms=prep["terms"]), claimed, review, at
                )

        if fault == "none":
            assert verify() == datetime.fromisoformat(claim["at"])
        else:
            with pytest.raises((ValueError, BlockingIOError)):
                verify()


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "manual",
        "subsequent",
        "unknown",
        "canceled",
        "sender",
        "different",
        "changed",
    ],
)
def test_interrupted_control_chain(tmp_path, fault):
    """只批准一次系统故障收尾。原票仍未核、人工否决或控制链改变不能重用签收。"""
    _, plan, prep = task(tmp_path)
    path = tmp_path / "isolated.db"
    switch = KillSwitchStore(path)
    switch.resume(confirm=True, operator="owner")
    for reason in (
        "strategy_runtime_failed:RuntimeError",
        "strategy_session_stopping",
        "strategy_session_finished_requires_review",
    ):
        switch.halt(reason)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE active_sender (id INTEGER,deployment TEXT,
            release TEXT,journal TEXT,ledger TEXT);
        INSERT INTO active_sender VALUES(1,'testing','prior','prior','');
        CREATE TABLE broker_submissions (client_id TEXT,request TEXT,result TEXT);
        CREATE TABLE broker_cancellations (order_id TEXT,requested_at TEXT,result TEXT);
        CREATE TABLE broker_statement_entries (id TEXT,body TEXT);
        """)
        prep.update(
            history=closing_history(db, plan),
            controls=digest([raw for _, _, raw in control_chain(db)]),
        )
        target = NS(deployment_id="testing")
        approval = dict(binding=dict(sequence=switch.sequence()), preparation=prep)
        switch.halt(
            "unfinished_strategy_shutdown",
            operator="owner" if fault == "manual" else "system",
        )
        if fault == "subsequent":
            switch.halt("new", operator="owner")
        elif fault == "different":
            prep["controls"] = "0" * 64
        elif fault == "unknown":
            db.execute("INSERT INTO broker_submissions VALUES ('exit','{}',NULL)")
        elif fault == "canceled":
            db.execute("INSERT INTO broker_cancellations VALUES ('5:1','now',NULL)")
        elif fault == "sender":
            db.execute("UPDATE active_sender SET release='other'")
        elif fault == "changed":
            db.execute("INSERT INTO broker_submissions VALUES ('other','{}','{}')")
        if fault == "none":
            check_controls(db, target, approval, plan)
        else:
            with pytest.raises(ValueError):
                check_controls(db, target, approval, plan)
        assert switch.status().state == "halted"


def test_interrupted_record_reuse(tmp_path):
    """整批核销可以在同一断点重读，后继事件、不同正文和旧水位全部拒绝。"""
    identity = JournalIdentity(
        deployment_id="testing",
        release_id="prior",
        strategy_id="baseline",
        created_at=datetime.now(UTC),
    )
    store = EventJournal(identity, tmp_path / "journal")
    events = [
        ("session_closed", dict(session="test"), "settled:test"),
        ("vnpy_shutdown", dict(state="verified"), "shutdown"),
    ]
    first = record_once(store, (0, None), events)
    assert first == record_once(store, (0, None), events)
    assert len(list(store.iter_events())) == 2
    with pytest.raises(ValueError):
        record_once(store, (0, None), events[:1])
    with pytest.raises(ValueError):
        store.append_many([("subsequent", {}, "wrong")], expected_tail=(0, None))
    assert not store.event("wrong")
    store.append("later", {})
    with pytest.raises(ValueError):
        record_once(store, (0, None), events)


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "clock",
        "revision",
        "source",
        "transfer",
        "control",
        "sequence",
        "unbound",
        "registration",
        "claim",
        "sale",
        "origin",
        "duplicate",
        "operator",
        "input",
        "ready",
        "postdated",
    ],
)
def test_control_grant_cannot_authorize_twice(tmp_path, fault):
    """单纯准备没有写权限。票据仅能绑定预先批准的下一次控制版本。"""
    now, _, prep = task(tmp_path)
    path = tmp_path / "cycle.json"
    binding = dict(control=30, sequence=83, release="target", sha256="3" * 64)
    prep.update(
        source="prior",
        source_sha256="4" * 64,
        source_sequence=8,
        checkpoint="5" * 64,
        settlement=dict(session="previous"),
    )
    approval = dict(binding=binding, preparation=prep)
    expected = dict(binding, control=31, sequence=85)
    with pytest.raises(FileNotFoundError):
        verify_activation(path, approval, expected)
    transfer = dict(
        source=prep["source"],
        source_sha256=prep["source_sha256"],
        source_tip=prep["source_tip"],
        source_sequence=8,
        original=prep["checkpoint"],
        target="target",
        sha256=binding["sha256"],
        checkpoint="6" * 64,
        prepared=digest(approval),
        claim="7" * 64,
        operator="owner",
        reconciled_at=now.isoformat(),
        reconciled=dict(sale="5:2"),
        settlement=prep["settlement"],
        ready="8" * 64,
    )
    if fault in {"registration", "origin", "unbound", "operator", "input", "ready"}:
        transfer[
            dict(
                registration="sha256",
                origin="original",
                unbound="prepared",
                operator="operator",
                input="settlement",
                ready="ready",
            )[fault]
        ] = "changed"
    if fault == "sale":
        transfer["reconciled"]["sale"] = "5:3"
    publish_json(tmp_path / "transfer.json", transfer)
    receipt = dict(
        activated_at=now.isoformat(),
        operator="owner",
        target="target",
        prepared=digest(approval),
        source_tip=prep["source_tip"],
        revision="a" * 64,
        receipt=digest(transfer),
        binding=expected.copy(),
        pid=29,
        checkpoint="9" * 64,
        ready="8" * 64,
        review=Review(
            pid=29,
            ticket="5:2",
            client="exit",
            prepared=digest(approval),
            claim="7" * 64,
            reviewed_at=now,
        ).model_dump(mode="json"),
    )
    if fault == "postdated":
        receipt["review"]["reviewed_at"] = (now + timedelta(seconds=1)).isoformat()
    if fault == "claim":
        receipt["review"]["claim"] = "8" * 64
    if fault == "duplicate":
        receipt["pid"] = 30
    if fault in {"control", "sequence"}:
        expected[fault] += 1
    if fault == "clock":
        receipt["activated_at"] = prep["takeover_before"]
    if fault in {"revision", "source", "transfer"}:
        receipt[{"source": "source_tip", "transfer": "receipt"}.get(fault, fault)] = (
            "changed"
        )
    publish_json(tmp_path / "activated.json", receipt)
    if fault == "none":
        verify_activation(path, approval, expected)
    else:
        with pytest.raises(ValueError):
            verify_activation(path, approval, expected)


@pytest.mark.parametrize(
    "fault", ["", "missing", "allocation", "template", "negative", "fraction"]
)
def test_base_holdings_in_new_checkpoint(tmp_path, fault):
    """唯一退出后的原仓只在底仓规则一致、数量可精确接续时进入目标组合。"""
    _, plan, prep = task(tmp_path)
    target = NS(
        risk_limits=NS(
            allocation_excluded_symbols=() if fault == "allocation" else ("R",)
        )
    )
    template = NS(unprotected_symbols=() if fault == "template" else ("R",))
    symbols = [] if fault == "missing" else ["R.SMART"]
    if fault == "negative":
        prep["positions"]["R"] = "-1"
    if fault == "fraction":
        prep["positions"]["R"] = "4.9"
    if fault:
        with pytest.raises(ValueError):
            retained_positions(prep, plan, target, template, symbols)
    else:
        assert retained_positions(prep, plan, target, template, symbols) == {
            "R.SMART": 100
        }


@pytest.mark.parametrize(
    "case",
    [
        "",
        "pending",
        "wrong_day",
        "third_party",
        "foreign",
        "future",
        "unregistered",
        "conflict",
        "quantity",
        "contract",
        "balance",
        "truncated",
        "replaced",
        "no_position",
    ],
)
def test_prior_valuation_requires_verified_statements(tmp_path, monkeypatch, case):
    """官方权益须和原仓、合约、分币种余额及已签收全日逐笔一致，分钟价单列。"""
    from decimal import Decimal

    from qrs.brokers.accounts import evidence
    from qrs.deployment.controls.stopped_session import statement_valuation
    from qrs.deployment.observation import statement_sources
    from qrs.deployment.observation.broker_observation import account_database

    start = datetime(2026, 12, 28, tzinfo=UTC)
    end = start + timedelta(days=1)
    now = end + timedelta(hours=1)
    file = tmp_path / "report.xml"
    file.write_bytes(b"example")
    settings = NS(storage_root=tmp_path)
    instance = NS(
        environment="paper", timezone="UTC", currency="USD", account_digest="sample"
    )
    path = account_database(settings, instance)
    path.parent.mkdir(parents=True)
    ref = dict(
        sha256=sha256_file(file),
        received_at=(
            now + timedelta(seconds=1) if case == "future" else now
        ).isoformat(),
    )
    with closing(sqlite3.connect(path)) as db, db:
        evidence.initialize(db)
        evidence.record(
            db,
            "wrong" if case == "third_party" else ref["sha256"],
            start,
            end - timedelta(seconds=int(case == "truncated")),
            case if case in ("pending", "conflict") else "verified",
            "report",
            now,
            "other" if case == "foreign" else instance.account_digest,
            path=file,
            signature=evidence.stamp(file),
        )
    if case == "replaced":
        file.write_bytes(b"changed")
    pos = NS(
        symbol="A",
        con_id=3 if case == "contract" else 2,
        quantity=Decimal(2),
        mark_price=Decimal("11"),
        currency="USD",
        fx_rate=1,
        value=Decimal(22),
    )
    nav = NS(
        day=start.date(),
        stock=Decimal(22),
        total=Decimal(100),
        positions=None if case == "no_position" else [pos],
    )
    period = NS(
        start=start.date(),
        end=end.date() if case == "wrong_day" else start.date(),
        net_assets=[nav],
        cash=[NS(currency="USD", ending=Decimal("78.000001"))],
    )
    monkeypatch.setattr(
        statement_sources,
        "selected_sources",
        lambda *args: [] if case == "unregistered" else [ref],
    )
    monkeypatch.setattr(
        statement_sources, "load_activity", lambda *args: NS(periods=[period])
    )
    proof = dict(
        session=start.date().isoformat(),
        closed=(end - timedelta(hours=3)).isoformat(),
        received_at=end.isoformat(),
        held="21.98",
        contracts=dict(A=2),
    )
    args = (
        settings,
        instance,
        ref,
        proof,
        dict(A="3" if case == "quantity" else "2"),
        dict(USD="77" if case == "balance" else "78"),
        now,
    )
    if case:
        with pytest.raises(ValueError):
            statement_valuation(*args)
    else:
        result = statement_valuation(*args)
        assert result["held"] == "22" and result["equity"] == "100"
        assert result["minute_held"] == "21.98" and result["statement"] == ref
        assert datetime.fromisoformat(result["received_at"]) == now


def _interrupt_rollback(identity, path):
    """同一临时库写入大于缓存的未提交修改，进程不执行清理。"""
    import signal

    journal = EventJournal(identity, path, reuse_rollback=True)
    db = journal._connect(readonly=False)
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "persist"
    assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
    db.execute("PRAGMA cache_size=4")
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE events SET payload=randomblob(16384)")
    os.kill(os.getpid(), signal.SIGKILL)


def test_durable_reused_journal(tmp_path):
    """强杀后回滚未提交页，原摘要、只读并发和下次写入均保持一致。"""
    import multiprocessing
    import signal

    identity = JournalIdentity(
        deployment_id="testing",
        release_id="cycle",
        strategy_id="baseline",
        created_at=datetime.now(UTC),
    )
    path = tmp_path / "journal"
    writer = EventJournal(identity, path, reuse_rollback=True)
    prior = writer.append_many([("batch", dict(leg=i), str(i)) for i in range(32)])
    sidecar = path / "events.sqlite3-journal"
    index = sidecar.stat().st_ino
    reader = EventJournal(identity, path, readonly=True)
    prior.append(writer.append("ack", dict(accepted=True)))
    assert index == sidecar.stat().st_ino
    assert list(reader.iter_events()) == prior
    child = multiprocessing.get_context("spawn").Process(
        target=_interrupt_rollback, args=(identity, path)
    )
    child.start()
    child.join(30)
    assert child.exitcode == -signal.SIGKILL
    reopened = EventJournal(identity, path, reuse_rollback=True)
    assert list(reopened.iter_events()) == prior
    after = reopened.append("after", dict(recovered=True))
    assert after.previous_digest == prior[-1].digest
    assert list(reader.iter_events()) == [*prior, after]


@pytest.mark.parametrize(
    "case",
    [
        "replace",
        "late",
        "new_control",
        "wrong_release",
        "wrong_approval",
        "no_reason",
        "activated",
        "transferring",
        "live",
    ],
)
def test_revoke_preparation_before_replacement(tmp_path, monkeypatch, case):
    """批准只撤原件一次，不能改变后续停单、已接管的发布或正式交易凭证。"""
    from qrs.deployment.controls import session_inputs, strategy_transfer
    from qrs.io import read_json

    now = datetime.now(UTC)
    day = "2030-01-03"
    terms = dict(
        session=day,
        opened=(now + timedelta(seconds=-1 if case == "late" else 60)).isoformat(),
    )
    reg = NS(directory=lambda _: tmp_path)
    target = NS(
        deployment_id="paper",
        release_id="a",
        environment="live" if case == "live" else "paper",
    )
    original = session_inputs._cycle_path(reg, target)
    successor = original.parent.parent / "b" / "cycle.json"
    binding = dict(sha256="a" * 64, control=68, sequence=86)
    approval = dict(binding=binding, preparation=dict(terms=terms))
    publish_json(original, approval)
    data = dict(cycle=approval, terms=terms)
    monkeypatch.setattr(strategy_transfer, "prepared_grant", lambda *_: data)
    monkeypatch.setattr(
        session_inputs,
        "_cycle_binding",
        lambda *_, **kwargs: (
            dict(binding, sequence=88) if case == "new_control" else binding
        ),
    )
    if case in ("activated", "transferring"):
        publish_json(
            original.with_name(
                "activated.json" if case == "activated" else "transfer.json"
            ),
            {},
        )
    with pytest.raises(ValueError, match="已有停单下准备"):
        strategy_transfer.require_free_preparation(successor, day)
    strategy_transfer.require_free_preparation(successor, "2030-01-04")

    def action():
        """发出仅限指定原件的复核命令。"""
        return strategy_transfer.revoke_preparation(
            reg,
            target,
            "b" * 64 if case == "wrong_release" else binding["sha256"],
            "c" * 64 if case == "wrong_approval" else digest(approval),
            operator="operator",
            reason=" " if case == "no_reason" else "确认前换包",
        )

    if case == "replace":
        result = action()
        assert read_json(original.with_suffix(".revoked")) == result
        assert result["preparation_sha256"] == digest(approval)
        strategy_transfer.require_free_preparation(successor, day)
        with pytest.raises(FileExistsError):
            action()
    else:
        with pytest.raises(ValueError):
            action()
        assert not original.with_suffix(".revoked").exists()
    assert read_json(original) == approval and not successor.exists()
