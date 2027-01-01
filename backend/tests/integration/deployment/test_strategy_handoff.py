"""在隔离模拟账本验证跨策略交接。保持停单，独立核验原票、费用、停机和中断恢复。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from qrs.brokers.accounts import ownership
from qrs.brokers.risk.stop import KillSwitchStore
from qrs.deployment.controls import strategy_transfer
from qrs.deployment.controls.strategy_handoff import _convert, _save, digest, successor
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import DeploymentManifest
from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.storage.event_journal import EventJournal


@pytest.fixture
def swap(tmp_path):
    """两套不同规则引用同一模拟账户。"""
    now = datetime.now(UTC)
    old = Deployment(
        deployment_id="example",
        name="模拟",
        currency="USD",
        strategy_id="one",
        environment="paper",
        account_digest="a" * 20,
        started_at=now,
        baseline_at=now,
        connection_profile_id="reader",
        metadata={"broker_kind": "ibkr"},
    )
    target = DeploymentManifest(
        deployment_id="example",
        release_id="next",
        strategy_id="two",
        environment="paper",
        account_digest=old.account_digest,
        broker={"kind": "ibkr", "parameters": {"profile": "reader"}},
        strategy_parameters={"capital_fraction": 0.1},
        symbols=["A", "BASE"],
        risk_limits={"max_order_notional": 1000},
    )
    root = tmp_path / "deployments" / "example"
    root.mkdir(parents=True)
    reg = Deployments(SimpleNamespace(storage_root=tmp_path, workspace_root=root))
    atomic_json(root / "deployment.json", old.model_dump(mode="json"))
    atomic_json(root / "control.json", dict(state="paused", revision=8))
    return reg, old, target, root


@pytest.mark.parametrize(
    "change", ["live", "profile", "source", "same", "account", "active", "experiment"]
)
def test_identity_change_rejected(swap, change):
    """不能将本操作扩展到实盘、不同账户或已绑定其他研究的部署。"""
    reg, old, target, root = swap
    atomic_json(
        root / "releases" / "prior.json",
        dict(
            deployment_id="example",
            release_id="prior",
            sha256="b" * 64,
            created_at=old.started_at.isoformat(),
        ),
    )
    source = "prior"
    assert successor(reg, old, target, source)["strategy_handoff"]["revision"] == 8
    if change == "live":
        old.environment = "live"
    if change == "profile":
        target.broker.parameters["profile"] = "other"
    if change == "source":
        source = "missing"
    if change == "same":
        target.strategy_id = old.strategy_id
    if change == "account":
        target.account_digest = "f" * 20
    if change == "active":
        reg.transition(old.deployment_id, "active", "抢先恢复")
    if change == "experiment":
        old.source_experiment_id = "old-research"
    with pytest.raises(ValueError):
        successor(reg, old, target, source)


def test_convert_wont_drop_position():
    """接收策略无法复原足量持仓时，禁止签收。"""
    blank = dict(intents={}, done={}, current={}, retired=[])
    cp = dict(instructions=blank)
    rule = SimpleNamespace(
        accept_protected_state=lambda **args: {"positions": ["A"]},
        load_state=lambda state: None,
        dump_state=lambda: {"positions": ["A"]},
        required=lambda: {"A"},
    )
    assert _convert(rule, cp, [], "day", {}, {"A"}) == dict(positions=["A"])
    with pytest.raises(ValueError, match="持仓"):
        _convert(rule, cp, [], "day", {}, {"A", "B"})


def test_observer_cannot_take_sender(swap):
    """观察包即使获得摘要也不能更新活动发送者或占用订单日志。"""
    _, old, target, root = swap
    path = root / "strategy-handoffs" / "next" / "receipt.json"
    _save(path, {"authorized": False})
    _save(path, {"authorized": False})
    with pytest.raises(ValueError, match="冲突"):
        _save(path, {"authorized": True})
    with pytest.raises(ValueError, match="观察"):
        strategy_transfer.commit_transfer(
            root, old, None, {}, {}, {"input_revision": None}, [], target, {}, "review"
        )
    assert not (root / "journals").exists()
    assert Deployment.model_validate(read_json(root / "deployment.json")) == old


def test_transfer_preserves_order_and_consumption(swap, monkeypatch):
    """新日志沿用两种消费水位和原票，不复制旧规则输入，所属策略只变一次。"""
    reg, old, target, root = swap
    target = target.model_copy(
        update={
            "observation_only": False,
            "deployment_hook": "stream",
            "execution_policy": target.execution_policy.model_copy(
                update={
                    "allow_order_submission": True,
                    "authorization_expires_at": datetime.now(UTC) + timedelta(hours=8),
                }
            ),
        }
    )
    receipt = dict(
        deployment="example",
        from_release="prior",
        from_strategy="one",
        to_strategy="two",
        release="prior",
        to_release="next",
        shutdown="d" * 64,
        session=(datetime.now(UTC) + timedelta(days=2)).date().isoformat(),
        input_revision="v2",
        account=old.account_digest,
        target_sha256="e" * 64,
        observations_only=False,
        rule_sha256=digest({"new": True}),
    )
    cp = dict(
        tickets={"1:7": {"state": "open"}},
        fills=["trade"],
        instructions={"current": {"1:7": "stop"}},
        variables={"pos_data": {"A.SMART": 2}, "rule_state": {"old": True}},
        input_reference={"digest": "old"},
    )
    converted = {"new": True}
    path = root / "strategy-handoffs" / "next"
    path.mkdir(parents=True)
    signed = dict(sha256=digest(receipt), review=receipt, rule_state=converted)
    _save(path / "receipt.json", signed)
    dbfile = root / "account.db"
    KillSwitchStore(dbfile).halt("review")
    with closing(sqlite3.connect(dbfile)) as db, db:
        db.executescript("""
        CREATE TABLE active_sender(id INTEGER PRIMARY KEY,
                                    deployment,release,journal,ledger);
        INSERT INTO active_sender VALUES (1,'example','prior','prior','');
        """)
        db.execute("BEGIN IMMEDIATE")
        fee = SimpleNamespace(kind="fee", entry_id="paid", linked_entry_id="trade")
        strategy_transfer.commit_transfer(
            root,
            old,
            db,
            cp,
            converted,
            receipt,
            [fee],
            target,
            {"files": {}},
            digest(receipt),
        )
        assert db.execute("SELECT * FROM active_sender").fetchone() == (
            1,
            "example",
            "next",
            "next",
            "",
        )
    assert KillSwitchStore(dbfile).status().state == "halted"
    assert Deployment.model_validate(read_json(path / "deployment.before.json")) == old
    assert Deployment.model_validate(
        read_json(root / "deployment.json")
    ) == old.model_copy(update={"strategy_id": "two"})
    folder = root / "journals" / "next"
    j = EventJournal(
        JournalIdentity.model_validate(read_json(folder / "run.json")),
        folder,
        readonly=True,
    )
    proof, after = list(j.iter_events())
    assert proof.kind == "strategy_release_handoff" and after.kind == "vnpy_checkpoint"
    value = after.payload
    for key in ("tickets", "fills", "instructions"):
        assert value[key] == cp[key]
    assert value["fees"] == ["paid"]
    assert value["variables"]["rule_state"] == converted
    assert "input_reference" not in value and "input_reference" in cp
    active = ("example", "next", "next", "")
    link = dict(from_strategy="one", to_strategy="two")
    verify = strategy_transfer.verify_transfer
    assert verify(root, target, "e" * 64, link, active) == signed
    for mismatch in [("example", "prior", "prior", ""), None]:
        with pytest.raises(ValueError, match="换版回执"):
            verify(root, target, "e" * 64, link, mismatch)
    # 模拟数据库提交后、替换登记前中断。只允许同一确认继续。
    atomic_json(root / "deployment.json", old.model_dump(mode="json"))
    monkeypatch.setattr(strategy_transfer, "account_database", lambda *args: dbfile)
    monkeypatch.setattr(ownership, "host_state_root", lambda: root.parent / "host")
    ledger = strategy_transfer.Ledger(reg.settings, dbfile, target)
    owner = {"location": ownership.location(ledger)}
    host = ownership.owner_file(ledger)
    host.parent.mkdir(parents=True)
    atomic_json(host, owner)
    with closing(sqlite3.connect(dbfile)) as db, db:
        db.execute("CREATE TABLE account_owner(id INTEGER PRIMARY KEY, binding)")
        db.execute("INSERT INTO account_owner VALUES(1, ?)", (json.dumps(owner),))
    finish = strategy_transfer.finish_registration
    with pytest.raises(ValueError, match="原移交"):
        finish(reg, target, "bad", "e" * 64, link)
    assert reg.get("example") == old
    for _ in range(2):
        result = finish(reg, target, signed["sha256"], "e" * 64, link)
        assert result["status"] == "transferred_halted"
        assert reg.get("example").strategy_id == "two"
        assert KillSwitchStore(dbfile).status().state == "halted"
        assert len(list(j.iter_events())) == 2

    # 历史只接受有原交接凭证的已发布末尾，不能把新写入归到接收策略。
    from qrs.deployment.observation.decision_journals import observe_decision_journals

    updated = reg.get("example")
    binding = dict(
        deployment_id="example",
        release_id="next",
        sha256=receipt["target_sha256"],
        strategy_handoff=dict(**link, from_release="prior"),
    )
    (root / "releases").mkdir()
    atomic_json(root / "releases/next.json", binding)
    identity = JournalIdentity(
        deployment_id="example",
        release_id="prior",
        strategy_id="one",
        created_at=old.baseline_at,
    )
    previous = EventJournal(identity, root / "journals/prior")
    prior = previous.append("vnpy_shutdown", {"state": "verified"}, "old")
    settings = SimpleNamespace(storage_root=root.parent.parent)
    state = {
        "decision_journals": {
            "prior": dict(sequence=prior.sequence, digest=prior.digest)
        }
    }
    markers = observe_decision_journals(settings, updated, state, None)
    assert markers["journal:prior"]["sequence"] == 1
    assert markers["journal:next"]["sequence"] == 2
    from qrs.deployment.observation.execution_reconciliation import contract_map
    from qrs.deployment.releases.input_revisions import publish_input_revision

    def prior_contract(day):
        """原策略仅能提供交接日前的合约来源，次日不能以同一旧登记重新签收。"""
        now = datetime.now(UTC)
        file = root / "proof.json"
        atomic_json(
            file,
            dict(
                session=day.date().isoformat(),
                release_id="observation",
                completed_at=now.isoformat(),
                order_submission=False,
                account_digest=old.account_digest,
                environment="paper",
                failures=[],
                verified=[
                    dict(
                        sec_type="STK",
                        symbol="A",
                        multiplier=1,
                        currency="USD",
                        con_id=28,
                    )
                ],
            ),
        )
        publish_input_revision(
            root / "session-inputs/input-updates",
            strategy_id=old.strategy_id,
            source_revision=day.date().isoformat(),
            available_at=now,
            symbols=["A"],
            inputs={"broker_instruments": file},
            publish_before=day,
        )

    prior_contract(datetime.now(UTC) + timedelta(days=1))
    assert next(iter(contract_map(root, updated).values()))[0] == 28
    with pytest.raises(ValueError, match="水位"):
        observe_decision_journals(settings, updated, {}, None)
    atomic_json(path / "receipt.json", dict(signed, sha256="0" * 64))
    with pytest.raises(ValueError, match="回执"):
        contract_map(root, updated)
    with pytest.raises(ValueError, match="回执"):
        observe_decision_journals(settings, updated, state, None)
    atomic_json(path / "receipt.json", signed)
    prior_contract(datetime.now(UTC) + timedelta(days=2))
    with pytest.raises(ValueError, match="交接"):
        contract_map(root, updated)
    previous.append("vnpy_submission", {"client_id": "unexpected"}, "late")
    with pytest.raises(ValueError, match="水位"):
        observe_decision_journals(settings, updated, state, None)


def test_day_package_is_mandatory(swap):
    """换版所需时段许可或当日日包缺失时，核验在装配行情之前停止。"""
    _, _, target, root = swap
    opened = datetime.now(UTC).replace(hour=14, minute=30) + timedelta(days=1)
    closed = opened + timedelta(hours=6, minutes=30)
    target.observation_only = False
    target.deployment_hook = "stream"
    target.execution_policy = target.execution_policy.model_copy(
        update={"allow_order_submission": True, "authorization_expires_at": closed}
    )
    for revision, message in [(None, "本日日包"), ("other", "未发布")]:
        with pytest.raises(ValueError, match=message):
            strategy_transfer.preflight_execution(
                root,
                target,
                None,
                {"tickets": {}},
                opened,
                closed,
                revision,
                root / "release_bundles" / "next",
            )


def test_review_inherited_protection(swap):
    """两次正式交接沿用一张原票。更换条款、倒序、缺桥和换票都不得认领。"""
    from copy import deepcopy

    from qrs.deployment.observation.decision_journals import observe_decision_journals
    from qrs.deployment.observation.review_activity import _inherited_receipt

    _, old, _, root = swap
    (root / "releases").mkdir()
    settings = SimpleNamespace(storage_root=root.parent.parent)
    request = dict(
        symbol="A",
        quantity="7",
        side="sell",
        reduce_only=True,
        order_type="stop",
        stop_price="12.30",
        time_in_force="gtc",
        client_order_id="c",
    )
    ticket = dict(state="open", order_id="t", request=request)
    state = dict(tickets={"t": ticket})
    previous = None
    cp = stop = None
    for name in ("start", "middle", "end"):
        ident = JournalIdentity(
            deployment_id="example",
            release_id=name,
            strategy_id=old.strategy_id,
            created_at=old.baseline_at,
        )
        journal = EventJournal(ident, root / "journals" / name)
        if previous:
            assert cp is not None and stop is not None
            atomic_json(
                root / "releases" / (name + ".json"),
                dict(deployment_id="example", release_id=name, sha256="b" * 64),
            )
            journal.append(
                "protected_release_handoff",
                dict(
                    from_release=previous,
                    to_release=name,
                    checkpoint=cp.digest,
                    source_tip=stop.digest,
                    target_sha="b" * 64,
                    protection={"A": "7.0"},
                ),
                "handoff",
            )
            journal.append("inherited_strategy_input", {}, "input")
        cp = journal.append("vnpy_checkpoint", state, "cp")
        stop = journal.append("vnpy_shutdown", {"state": "verified"}, "shutdown")
        previous = name
    marks = observe_decision_journals(settings, old, {}, None)
    source = "journal:start"
    destination = "journal:end"
    term = dict(request=request, source_run_id=source)
    parent = dict(order_id="t", status="open", at=old.baseline_at.isoformat())
    event = dict(
        source_run_id=destination,
        source_sequence=4,
        journal_id="end",
        payload=dict(
            at=datetime.now(UTC).isoformat(),
            order_id="t",
            client_id="c",
            status="filled",
            receipt=dict(ticket, state="filled"),
        ),
    )
    assert _inherited_receipt(marks, term, parent, event)
    assert not _inherited_receipt(marks, term, dict(parent, status="filled"), event)
    assert not _inherited_receipt(marks, term, dict(parent, order_id="other"), event)
    assert not _inherited_receipt(marks, term, parent, dict(event, source_sequence=3))
    for change in [
        dict(quantity="8"),
        dict(stop_price="1"),
        dict(client_order_id="wrong"),
    ]:
        changed = deepcopy(event)
        changed["payload"]["receipt"]["request"].update(change)
        assert not _inherited_receipt(marks, term, parent, changed)
    for change in [
        dict(source=destination),
        dict(tip="bad"),
        dict(tickets={}),
        dict(at=(datetime.now(UTC) + timedelta(hours=1)).isoformat()),
    ]:
        altered = deepcopy(marks)
        altered["journal:middle"]["inherited_stops"].update(change)
        assert not _inherited_receipt(altered, term, parent, event)
    del marks["journal:middle"]["inherited_stops"]
    assert not _inherited_receipt(marks, term, parent, event)
