"""在隔离账本核验节点销毁、交接中断、停单和原止损保护。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from qrs.brokers.accounts import ownership
from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus
from qrs.brokers.risk.stop import KillSwitchStore
from qrs.deployment.controls.owner_recovery import Ledger, _checkpoint, _review
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import ResourceBusy


@pytest.fixture
def account(tmp_path, monkeypatch):
    """模拟原节点及新节点共享同一存储，保留已确认的一张两股止损单。"""
    monkeypatch.setattr(ownership, "host_state_root", lambda: tmp_path / "state")
    settings = SimpleNamespace(workspace_root=tmp_path / "workspace")
    manifest = SimpleNamespace(
        deployment_id="sample",
        release_id="v1",
        account_digest="a" * 20,
        environment="paper",
        broker=SimpleNamespace(kind="ibkr"),
        risk_limits=SimpleNamespace(allocation_excluded_symbols=["BASE"]),
    )
    session = Ledger(settings, tmp_path / "ledger.db", manifest)
    KillSwitchStore(session.database).halt("stop")
    binding = dict(
        location={**ownership.location(session), "host": "gone", "device": 111},
        generation="old",
    )
    file = ownership.owner_file(session)
    atomic_json(file, binding)
    req = BrokerOrderRequest(
        client_order_id="protection",
        symbol="AAA",
        side="sell",
        quantity=2,
        order_type="stop",
        stop_price=97,
        time_in_force="gtc",
        reduce_only=True,
    )
    order = BrokerOrderStatus(
        order_id="1:3", request=req, state="open", broker_status="PreSubmitted"
    )
    state = dict(
        variables=dict(pos_data={"AAA.SMART": 2}),
        tickets={"1:3": order.model_dump(mode="json")},
        fills=[],
    )
    now = datetime.now(UTC)
    with closing(sqlite3.connect(session.database)) as db, db:
        db.executescript("""
        CREATE TABLE account_owner(id INTEGER PRIMARY KEY,binding TEXT);
        CREATE TABLE active_sender(id INTEGER PRIMARY KEY,deployment TEXT,
                                   release TEXT,journal TEXT,ledger TEXT);
        INSERT INTO active_sender VALUES(1,'sample','v1','v1','');
        CREATE TABLE broker_submissions(client_id TEXT,request TEXT,result TEXT);
        CREATE TABLE broker_cancellations(order_id TEXT,result TEXT);
        CREATE TABLE broker_statement_entries(body TEXT);
        CREATE TABLE broker_observations(at TEXT PRIMARY KEY,body TEXT);
        """)
        db.execute("INSERT INTO account_owner VALUES(1,?)", (json.dumps(binding),))
        db.execute(
            "INSERT INTO broker_submissions VALUES('protection',?,?)",
            (req.model_dump_json(), order.model_dump_json()),
        )
        for i in (20, 4):
            at = (now - timedelta(seconds=i)).isoformat()
            body = dict(
                account=dict(
                    account_id=manifest.account_digest,
                    currency="USD",
                    cash=1500,
                    equity=2200,
                    available_funds=1400,
                    cash_by_currency={"USD": "1500"},
                    observed_at=at,
                ),
                release_id="readonly",
                observer_pid=123,
                positions_complete=True,
                positions=[
                    dict(symbol="AAA", quantity="2"),
                    dict(symbol="BASE", quantity="5"),
                ],
                open_orders=[order.model_dump(mode="json")],
            )
            db.execute(
                "INSERT INTO broker_observations VALUES(?,?)", (at, json.dumps(body))
            )

    def verify(db):
        """模拟既定观察进程的两次连续快照。"""
        return _review(
            db, manifest, state, (123, "readonly", now - timedelta(seconds=50)), now
        )

    def run(digest=None):
        """预检或确认单一主机的迁移。"""
        return ownership.recover_paper_owner(
            session, "gone", verify=verify, confirm_review=digest
        )

    return session, file, run


def test_recovery_keeps_sender_protection_and_halt(account):
    """预检不改登记，原写者排他，交接后保留所有委托与停单。"""
    session, file, run = account
    preview = run()
    assert preview["positions"] == {"AAA": "2"} and preview["retained"] == {"BASE": "5"}
    assert preview["stops"] == {"1:3": ["AAA", "2", "97", "gtc"]}
    assert read_json(file)["generation"] == "old"
    with ownership.writer_lock(session, manage=True), pytest.raises(ResourceBusy):
        run(preview["sha256"])
    with pytest.raises(PermissionError):
        run("incorrect")
    assert run(preview["sha256"])["status"] == "recovered_halted"
    with (
        ownership.writer_lock(session),
        closing(sqlite3.connect(session.database)) as db,
    ):
        assert read_json(file) == json.loads(
            db.execute("SELECT binding FROM account_owner").fetchone()[0]
        )
        assert db.execute("SELECT * FROM active_sender").fetchone() == (
            1,
            "sample",
            "v1",
            "v1",
            "",
        )
        assert db.execute("SELECT count(*) FROM broker_submissions").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM broker_cancellations").fetchone() == (
            0,
        )
        assert db.execute("SELECT count(*) FROM broker_observations").fetchone() == (2,)
    assert KillSwitchStore(session.database).status().state == "halted"
    with pytest.raises(PermissionError):
        run(preview["sha256"])


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE active_sender SET release='other'",
        "UPDATE broker_submissions SET result=NULL",
        "INSERT INTO broker_cancellations VALUES('1:3',NULL)",
        "UPDATE broker_observations SET body="
        "json_set(body,'$.open_orders[0].order_id','1:9')",
        "UPDATE broker_observations SET body="
        "json_set(body,'$.open_orders[0].request.stop_price',96)",
        "UPDATE broker_observations SET body="
        "json_set(body,'$.open_orders[0].broker_status','PendingCancel')",
        "UPDATE broker_observations SET body="
        "json_set(body,'$.positions[0].quantity',3)",
        "UPDATE broker_observations SET body="
        "json_set(body,'$.account.cash_by_currency.USD','0')",
        "UPDATE broker_observations SET body=json_set(body,'$.observer_pid',333)",
        "DELETE FROM broker_observations WHERE rowid=1",
        "UPDATE account_owner SET binding=json_set(binding,'$.location.inode',0)",
    ],
)
def test_recovery_rejects_changed_facts(account, sql):
    """交易或注册事实有异，交接必须保留原归属。"""
    session, file, run = account
    digest = run()["sha256"]
    with closing(sqlite3.connect(session.database)) as db, db:
        db.execute(sql)
    with pytest.raises((ValueError, PermissionError)):
        run(digest)
    assert read_json(file)["generation"] == "old"


def test_recovery_rejects_live_and_resumed(account):
    """禁止迁移实盘或已恢复交易的账户。"""
    session, file, run = account
    session.manifest.environment = "live"
    with pytest.raises(PermissionError):
        run()
    session.manifest.environment = "paper"
    KillSwitchStore(session.database).resume(confirm=True, operator="sample")
    with pytest.raises(ValueError, match="停单"):
        run()
    assert read_json(file)["generation"] == "old"


def test_recovery_interrupted(account):
    """文件已写、数据库未提交时，重试须复核同一原件。"""
    session, file, run = account
    digest = run()["sha256"]
    with closing(sqlite3.connect(session.database)) as db, db:
        db.execute(
            "CREATE TRIGGER fail BEFORE UPDATE ON account_owner "
            "BEGIN SELECT RAISE(ABORT,'fault'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        run(digest)
    binding = read_json(file)
    with pytest.raises(PermissionError), ownership.writer_lock(session):
        pytest.fail("中断时禁止启用")
    with closing(sqlite3.connect(session.database)) as db, db:
        db.execute("DROP TRIGGER fail")
    assert run(digest)["status"] == "recovered_halted"
    assert binding == read_json(file)


@pytest.mark.parametrize(
    "change",
    ["none", "unfinished", "pending", "mismatch", "stale", "overlap", "unknown"],
)
def test_shutdown_checkpoint(change):
    """保留已退役动作，拒绝未结束输入、过期检查点和互相矛盾的动作。"""

    def event(seq, kind, **payload):
        """构造含顺序和归属的日志样本。"""
        return SimpleNamespace(
            sequence=seq, kind=kind, payload=payload, event_id=kind, digest=str(seq)
        )

    work = dict(
        intents={"submit": {}, "cancel": {}}, done={"submit": "1:3"}, retired=["cancel"]
    )
    context = event(2, "strategy_input", input_version="day")
    state = event(
        3,
        "vnpy_checkpoint",
        release="v1",
        runtime_identity="runtime",
        input_reference={"version": "day"},
        instructions=work,
        tickets={"1:3": {}},
    )
    stop = event(5, "vnpy_shutdown", state="verified")
    first = event(1, "deployment_input")
    first.event_id = "input:one"
    complete = event(4, "deployment_complete")
    complete.event_id = "complete:one"
    events = [first, context, state, complete, stop]
    if change == "unfinished":
        events.remove(complete)
    elif change == "pending":
        stop.payload["state"] = "pending"
    elif change == "mismatch":
        context.payload["input_version"] = "other"
    elif change == "stale":
        events.insert(-1, event(5, "strategy_input", input_version="day"))
        stop.sequence = 6
    elif change == "overlap":
        work["retired"].append("submit")
    elif change == "unknown":
        work["intents"]["other"] = {}
    source = SimpleNamespace(
        config=JournalIdentity(
            deployment_id="sample",
            release_id="v1",
            strategy_id="test",
            created_at=datetime.now(UTC),
        ),
        iter_events=lambda: iter(events),
        latest_event={e.kind: e for e in events}.get,
        latest_payload={
            "deployment_contract": {"runtime_identity": "runtime"},
            "observation_started": {"event_id": "one"},
            "observation_complete": {"event_id": "one"},
        }.get,
    )
    if change == "none":
        assert _checkpoint(source) == (state.payload, stop.digest)
    else:
        with pytest.raises(ValueError):
            _checkpoint(source)


def test_flat_recovery_binds_previous_workspace(account, tmp_path):
    """空仓迁移只接受已声明的原路径和同一原账本，两次核对都要有现金与停机证据。"""
    session, original, _ = account
    old = session.settings.workspace_root
    old.mkdir()
    session.manifest.broker.kind = "alpaca"
    session.settings.workspace_root = tmp_path / "new"
    atomic_json(ownership.owner_file(session), read_json(original))
    proof = dict(shutdown="verified")

    def recover(path, digest=None):
        """使用同一声明的原机和接收方。"""
        return ownership.recover_paper_owner(
            session,
            "gone",
            verify=lambda db: proof,
            previous_workspace=path,
            confirm_review=digest,
        )

    with pytest.raises(PermissionError):
        recover(old)
    proof["flat_cash_evidence"] = "matched"
    with pytest.raises(PermissionError):
        recover(tmp_path)
    record = recover(old)
    assert record["source_workspace"] == str(old)
    proof["flat_cash_evidence"] = "different"
    with pytest.raises(PermissionError):
        recover(old, record["sha256"])
    proof["flat_cash_evidence"] = "matched"
    assert recover(old, record["sha256"])["status"] == "recovered_halted"
    assert KillSwitchStore(session.database).status().state == "halted"


def test_writer_keeps_no_read_transaction(account, monkeypatch):
    """账户持有人可复用已打开的日志，独立停单必须可写且能完成检查点。"""
    session, _, recover = account
    recover(recover()["sha256"])
    switch = KillSwitchStore(session.database)
    opened = []
    connect = sqlite3.connect

    def tracked(*args, **kwargs):
        """记录账户持有人用过的连接，退出后须全部关闭。"""
        connection = connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked)
    with pytest.raises(InterruptedError):
        with ownership.writer_lock(session):
            (owner,) = opened
            assert not owner.in_transaction
            switch.halt("二次停单", operator="other", explicit=True)
            with closing(connect(session.database)) as independent:
                assert independent.execute("PRAGMA synchronous").fetchone() == (2,)
                assert independent.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone() == (0, 0, 0)
            assert owner.execute(
                "SELECT MAX(sequence) FROM deployment_kill_switch_events"
            ).fetchone() == (2,)
            assert not owner.in_transaction
            raise InterruptedError()
    with pytest.raises(sqlite3.ProgrammingError):
        owner.execute("SELECT 1")
    with ownership.writer_lock(session):
        assert switch.sequence() == 2
