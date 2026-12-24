"""用隔离账户原件和实际事件日志验证自动版本准入不改变停单。"""

import hashlib
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest
from support.broker_fixtures import registered_manifest

from qrs.brokers.contracts import (
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerStatementEntry,
)
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.releases.maturity import fingerprint, maturity, require_admitted
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
from qrs.storage.atomic import atomic_json
from qrs.storage.event_journal import EventJournal


def test_observation_and_change(tmp_path):
    """空跑不能晋级，纸面账户的完整持有周期和低频预设只准入对应内容。"""
    settings, m = registered_manifest(tmp_path)
    key = m.deployment_id
    folder = settings.storage_root / "deployments" / key
    s = BrokerDeploymentSession(settings, m)
    s.kill_switch.halt("keep")
    assert maturity(settings, key)["phase"] == "development"
    assert fingerprint(m, {"docs/index.md": "a"}) == fingerprint(m, {})
    version = fingerprint(m, {"algo.py": "A"})
    binding = dict(behavior=version, deployment_id=key)
    atomic_json(folder / "releases" / (m.release_id + ".json"), binding)
    args = dict(
        operator="operator", release=m.release_id, criteria=dict(sessions=1, cycles=1)
    )
    maturity(settings, key, "observe", **args)
    with pytest.raises(PermissionError):
        maturity(settings, key, "observe", **args)
    run = JournalIdentity(
        deployment_id=key,
        release_id=m.release_id,
        strategy_id=m.strategy_id,
        created_at=datetime.now(UTC),
    )
    j = EventJournal(run, folder / "journals" / m.release_id)
    j.append("vnpy_shutdown", {"state": "verified"})
    assert not maturity(settings, key)["eligible"]
    for client, side in (("A", "buy"), ("B", "sell")):
        now = datetime.now(UTC)
        req = BrokerOrderRequest(
            symbol="TEST",
            side=side,
            quantity=1,
            order_type="limit",
            limit_price=1,
            client_order_id=client,
            reduce_only=side == "sell",
        )
        status = BrokerOrderStatus(
            request=req,
            order_id=client,
            state="filled",
            filled_quantity=1,
            average_price=1,
        )
        j.append(
            "vnpy_submission",
            dict(
                at=now.isoformat(),
                decision_id="d" + client,
                client_id=client,
                request=req.model_dump(mode="json"),
                release_id=m.release_id,
            ),
        )
        qty = 1 if side == "buy" else -1
        entry = BrokerStatementEntry(
            entry_id=client,
            symbol="TEST",
            quantity=qty,
            kind="fill",
            price=1,
            occurred_at=now,
            currency="USD",
            cash_amount=-qty,
            source="test",
            client_order_id=client,
            order_id=client,
        )
        with closing(sqlite3.connect(s.database)) as db, db:
            db.execute(
                "INSERT INTO broker_submissions VALUES(?,?,?)",
                (client, req.model_dump_json(), status.model_dump_json()),
            )
            db.execute(
                "INSERT INTO broker_statement_entries VALUES(?,?,?)",
                (client, entry.model_dump_json(), now.isoformat()),
            )
    j.append("vnpy_shutdown", {"state": "verified"})
    assert maturity(settings, key)["eligible"]
    with pytest.raises(PermissionError):
        maturity(settings, key, "promote", operator="test")
    proof = tmp_path / "verified.json"
    checks = dict(
        environment="paper", behavior=version, decision_seconds=8, quote_seconds=6
    )
    for name in (
        "parity",
        "funding",
        "protection",
        "partial",
        "disconnect",
        "intervention",
        "restart",
        "reconciliation",
    ):
        (tmp_path / name).write_text(name)
        checks[name] = dict(
            file=name, passed=True, sha256=hashlib.sha256(name.encode()).hexdigest()
        )
    atomic_json(proof, checks)
    assert (
        maturity(settings, key, "promote", operator="test", proof=proof)["phase"]
        == "mature"
    )
    require_admitted(settings, m)
    atomic_json(
        folder / "releases" / "other.json",
        dict(binding, behavior=fingerprint(m, {"algo.py": "B"})),
    )
    with pytest.raises(PermissionError):
        require_admitted(settings, m.model_copy(update=dict(release_id="other")))
    maturity(settings, key, "withdraw", operator="test")
    with pytest.raises(PermissionError):
        require_admitted(settings, m)
    maturity(settings, key, "development", operator="test")
    require_admitted(settings, m)
    assert s.kill_switch.status().state == "halted"


def test_account_survives_strategy_failure(tmp_path):
    """沿用同一写入者，在策略失联、拒绝伪造及旧计划失效后仍可人工处置。"""
    import socket
    import subprocess
    import sys
    from datetime import timedelta
    from threading import Thread

    from qrs.brokers.accounts.direct import AccountProfile, DirectAccount
    from qrs.brokers.contracts import BrokerQuote
    from qrs.brokers.orders.manual import Command, ManualControl
    from qrs.deployment.runtime.account_link import StrategyLink

    settings, m = registered_manifest(tmp_path)
    m = m.model_copy(update=dict(symbols=("TEST",)))
    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=2)
    profile = AccountProfile(
        environment=m.environment,
        broker=m.broker,
        risk_limits=m.risk_limits,
        account_digest=m.account_digest,
        operator="test",
        history_start=now - timedelta(seconds=1),
        expires_at=deadline,
        quantity_limit=5,
        writable=True,
        symbols=m.symbols,
    )
    owner = DirectAccount(settings, profile)
    run = JournalIdentity(
        deployment_id=m.deployment_id,
        release_id=m.release_id,
        strategy_id=m.strategy_id,
        created_at=now,
    )
    j = EventJournal(
        run,
        settings.storage_root
        / "deployments"
        / m.deployment_id
        / "journals"
        / m.release_id,
    )
    with owner.connected(claim=True):
        owner.broker.process_quote(
            BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=datetime.now(UTC))
        )
        owner.enable(owner.kill_switch.sequence())
        control = ManualControl(owner)
        link = StrategyLink(control, m, j)
        link.activate()
        old = link.snapshot()
        control.execute(Command(action="pause", id="pause", deadline=deadline))
        control.execute(
            Command(
                action="continue",
                id="resume",
                sequence=control.revision,
                deadline=deadline,
            )
        )
        req = BrokerOrderRequest(
            symbol="TEST",
            side="buy",
            quantity=1,
            order_type="limit",
            limit_price=100,
            client_order_id="auto",
            submit_before=deadline,
        )
        j.append(
            "vnpy_submission",
            dict(
                client_id="auto",
                decision_id="d",
                release_id=m.release_id,
                request=req.model_dump(mode="json"),
            ),
        )
        with pytest.raises(PermissionError):
            link.submit(old["token"], "d", req)
        assert link.submit(link.snapshot()["token"], "d", req).state == "filled"
        parent, child = socket.socketpair()
        thread = Thread(target=link.serve, args=(parent,))
        thread.start()
        with child:
            code = """import os,sys,socket,json
s=socket.socket(fileno=int(sys.argv[1]))
s.sendall(json.dumps(dict(action="buy",manual=True)).encode()+bytes([10]))
assert not json.loads(s.recv(2048))["ok"]
os._exit(42)
"""
            worker = subprocess.run(
                [sys.executable, "-c", code, str(child.fileno())],
                pass_fds=(child.fileno(),),
                timeout=5,
            )
            assert worker.returncode == 42
        thread.join(3)
        assert not thread.is_alive() and control.link is None
        assert owner.armed and owner.writer_held and owner.broker.health().healthy
        result = control.execute(
            Command(
                id="exit",
                action="sell",
                symbol="TEST",
                price=99,
                quantity=1,
                deadline=deadline,
            )
        )
        assert result["state"] == "filled" and not owner.broker.positions()
