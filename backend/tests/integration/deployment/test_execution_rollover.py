"""模拟周期按实际核账原件跨越网关日界，迟到费用保持原身份。"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from qrs.brokers.adapters.ibkr.execution_history import ExecutionHistory, commission
from qrs.brokers.contracts import BrokerStatementEntry
from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "before",
        "missing",
        "stale",
        "cycle",
        "history",
        "zone",
        "early",
        "quantity",
        "receipt",
        "progress",
        "pending",
        "missing_fill",
        "control",
        "order",
        "wrong_key",
    ],
)
def test_daily_execution_window(fault):
    """核账回执只允许滚动本周期原生账户窗口，未结算的交易日仍由新开门禁独立限制。"""
    day = "2026-12-29"
    midnight = datetime(2026, 12, 29, 5, tzinfo=UTC)
    close = midnight + timedelta(hours=16)
    now = midnight + timedelta(days=1)
    cycle = {"tag": "test"}
    start = midnight - timedelta(days=1) if fault == "history" else midnight
    manifest = NS(
        environment="paper",
        broker=NS(kind="ibkr"),
        observation=NS(statement_start=start),
        execution_policy=NS(cycle_sessions=(day, "2026-12-30")),
    )
    authorization = NS(
        digest="auth",
        kind="session_authorization",
        sequence=1,
        payload={
            "terms": {"session": day, "closed": close.isoformat()},
            "cycle": cycle,
        },
    )
    stamp = (
        close - timedelta(seconds=1)
        if fault == "early"
        else close + timedelta(seconds=1)
    )
    proof = NS(
        kind="session_reconciled",
        sequence=4,
        payload=dict(
            session=day,
            authorization="other" if fault == "stale" else "auth",
            at=stamp.isoformat(),
            fills=["f1"],
        ),
    )
    events = {
        "session:" + day: authorization,
        "ledger:" + day: proof,
        "settlement-input:" + day: NS(sequence=3, digest="receipt"),
        "settled:" + day: NS(
            sequence=5, payload=dict(receipt="receipt", authorization="auth")
        ),
    }
    if fault == "missing":
        del events["ledger:" + day]
    if fault == "pending":
        del events["settled:" + day]
        del events["settlement-input:" + day]
    if fault == "receipt":
        events["settled:" + day].payload["receipt"] = "unknown"
    if fault == "order":
        proof.sequence = 6
    if fault == "wrong_key":
        proof.kind = "strategy_input"
    current = now - timedelta(microseconds=1) if fault == "before" else now
    session = NS(
        manifest=manifest,
        clock=NS(now=lambda: current),
        session_grant=dict(cycle={"tag": "changed"} if fault == "cycle" else cycle),
        broker=NS(
            adapter_id="ibkr",
            native=NS(day_start=lambda _: now + timedelta(hours=int(fault == "zone"))),
            positions=lambda: [],
            open_orders=lambda: [],
        ),
    )
    checked = []

    def known():
        """未决提交始终禁止切换到次日窗口。"""
        if fault == "control":
            raise PermissionError("unknown")
        checked.append(True)

    session.require_known_outcomes = known
    portfolio = NativePortfolio.__new__(NativePortfolio)
    portfolio.session = session
    portfolio.store = NS(event=events.get)
    portfolio.strategy = NS(pos_data={})
    portfolio.suffix = ".SMART"
    portfolio._protection_gap = lambda positions: None
    portfolio.seen = set() if fault == "missing_fill" else {"f1"}
    portfolio.gateway = NS(
        progress={} if fault == "progress" else {"f1": 1},
        tickets={"7": NS(filled_quantity=Decimal(5), state="filled")},
        filled={"7": Decimal(4 if fault == "quantity" else 5)},
    )
    if fault == "before":
        assert portfolio._execution_start() == midnight and not checked
    elif fault in ("", "pending"):
        assert portfolio._execution_start() == now
        assert portfolio._execution_start() == now and checked == [True]
        assert (
            portfolio.seen == {"f1"}
            and manifest.observation.statement_start == midnight
        )
    else:
        with pytest.raises(PermissionError):
            portfolio._execution_start()


@pytest.mark.parametrize(
    "fault",
    ["", "future", "unknown", "consumed", "no_fee", "wrong_link", "wrong_ticket"],
)
def test_late_fee_in_native_window(tmp_path, fault):
    """已消费逐笔换日后只交付关联费用，当前窗口不重投，缺项不填零。"""
    boundary = datetime(2026, 12, 30, 5, tzinfo=UTC)
    occurred = boundary + timedelta(seconds=1 if fault == "future" else -1)
    fill = BrokerStatementEntry(
        entry_id="ibkr-execution:f",
        kind="fill",
        currency="USD",
        source="test",
        occurred_at=occurred,
        cash_amount=-20,
        price=10,
        quantity=2,
        client_order_id="entry",
        symbol="A",
        order_id="7:42",
    )
    fee = commission(fill, Decimal("1.000003"), "USD", "test")
    if fault == "wrong_link":
        fee = fee.model_copy(update={"linked_entry_id": "ibkr-execution:other"})
    if fault == "wrong_ticket":
        fee = fee.model_copy(update={"order_id": "7:99"})
    dbpath = tmp_path / "account.db"
    with closing(sqlite3.connect(dbpath)) as db, db:
        db.execute(
            "CREATE TABLE broker_statement_entries(id TEXT PRIMARY KEY,body TEXT)"
        )
        for item in [fill] if fault == "no_fee" else [fill, fee]:
            db.execute(
                "INSERT INTO broker_statement_entries VALUES(?,?)",
                (item.entry_id, item.model_dump_json()),
            )
    history = NS(database=dbpath, adapter=NS(config=NS(account_digest="test")))
    seen = set() if fault == "unknown" else {fill.entry_id}
    fees = {fee.entry_id} if fault == "consumed" else set()
    if fault.startswith("wrong_"):
        with pytest.raises(ValueError):
            ExecutionHistory.prior_fees(history, seen, fees, boundary)
    else:
        assert ExecutionHistory.prior_fees(history, seen, fees, boundary) == (
            [] if fault else [fee]
        )


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "changed",
        "missing",
        "extra",
        "invalid",
        "new_intent",
        "external",
        "duplicates",
    ],
)
def test_overnight_one_account_view(fault):
    """平稳值守只读取一轮。当代失效独立重查，实际仓单冲突仍拒绝继续。"""
    from qrs.brokers.contracts import AccountSnapshotChanged

    p = NativePortfolio.__new__(NativePortfolio)
    p.stopping = True
    p.market_inputs = None
    p.strategy = NS(pos_data={"A.SMART": 10})
    p.suffix = ".SMART"
    p.seen = set()
    p.gateway = NS(tickets={}, progress={}, unreported=lambda: [])
    p.protection_coverage = lambda: []
    p.drain_protection = lambda: None
    p.store = NS(append=lambda *args: None)
    p.engine = NS(working=NS(snapshot=lambda: {}))
    log = []
    holding = NS(symbol="A", quantity=Decimal(10))
    legs = {
        "missing": [],
        "extra": [holding, NS(symbol="B", quantity=20)],
        "duplicates": [holding, holding],
    }
    view = (
        object(),
        legs.get(fault, [holding]),
        [NS(order_id="external")] if fault == "external" else [],
    )
    batch = view, datetime.now(UTC), []
    broker = NS(adapter_id="ibkr", positions=lambda: [holding], open_orders=lambda: [])
    p.session = NS(
        broker=broker,
        require_known_outcomes=lambda: None,
        observe=lambda: log.append("independent"),
        clock=NS(now=lambda: datetime.now(UTC)),
    )

    def read():
        """仅空闲路径可复用整户。"""
        log.append("read")
        return batch if fault != "invalid" else None

    def refresh(*, decision_batch):
        """模拟代次失效只发生一次。"""
        log.append("refresh")
        assert decision_batch is (None if fault == "invalid" else batch)
        if fault == "changed" and log.count("read") == 1:
            raise AccountSnapshotChanged("本轮失效")

    def advance(*, stopping):
        """如果核对引出保护动作，保留单独的动作后回读。"""
        assert stopping
        if fault == "new_intent":
            p.engine.working.snapshot = lambda: dict(orders=1)

    def record(current):
        """消费的观察和判断共用一个对象。"""
        assert current is view
        log.append("record")
        return {"generation": 2}

    p._idle_batch = read
    p.refresh = refresh
    p.advance = advance
    p.session.record_ordinary = record
    p.checkpoint = lambda **kwargs: log.append("checkpoint")
    if fault in {"missing", "extra", "external", "duplicates"}:
        with pytest.raises(PermissionError):
            p.observe_carry()
        assert "record" not in log
    else:
        p.observe_carry()
        assert log.count("read") == 1 + int(fault == "changed")
        assert log[-2:] == [
            "independent" if fault in {"new_intent", "invalid"} else "record",
            "checkpoint",
        ]


def test_unchanged_overnight_checkpoint():
    """只省略内容逐字相同的空闲检查点。状态、迟到费用与原子事件仍立即提交。"""
    p = NativePortfolio.__new__(NativePortfolio)
    committed = []
    p.store = NS(append_many=committed.extend)
    p.session = NS(
        manifest=NS(release_id="r1"), clock=NS(now=lambda: datetime.now(UTC))
    )
    p.protection_state = None
    p.protection_coverage = lambda: []
    p.engine = NS(staged=[], working=NS(snapshot=lambda: {}))
    data = {"quantity": 3}
    p.strategy = NS(
        get_variables=lambda: {
            "rule_state": dict(data),
            "inited": True,
            "trading": False,
        }
    )
    p.gateway = NS(tickets={}, progress={}, unreported=lambda: [])
    p.seen, p.fees = set(), set()
    p.last_bar = p.input_reference = None
    p.runtime_identity, p.symbols = "test", ["A"]
    for _ in range(40):
        p.checkpoint(only_changes=True)
    assert len(committed) == 1
    data["quantity"] = 2
    p.checkpoint(only_changes=True)
    p.fees.add("fee")
    p.checkpoint(only_changes=True)
    p.engine.staged.append(("strategy_fee", dict(id="fee"), "fee"))
    p.checkpoint(only_changes=True)
    p.checkpoint()
    assert [e[0] for e in committed] == ["vnpy_checkpoint"] * 3 + ["strategy_fee"] + [
        "vnpy_checkpoint"
    ] * 2
    assert committed[0][1]["variables"]["rule_state"]["quantity"] == 3
    assert committed[1][1]["variables"]["rule_state"]["quantity"] == 2
    assert committed[2][1]["fees"] == ["fee"]
    assert all(e[1]["unreported"] == [] for e in committed if e[0] == "vnpy_checkpoint")


@pytest.mark.parametrize("case", ["midnight", "old", "paper_sim", "permanent"])
def test_delayed_start_of_execution_query(case):
    """起点与实际调用恰好跨日时按新日复查。真实历史缺口不允许被重试掩盖。"""
    from qrs.brokers.adapters.ibkr.execution_history import ExecutionCoverageGap

    now = datetime(2026, 12, 30, 5, tzinfo=UTC)
    current = [now - timedelta(microseconds=1)]
    calls = []

    def read():
        """模拟整户核实刚开始，券商已比计算查询起点时多走了一天。"""
        calls.append(current[0])
        if len(calls) == 1 or case == "permanent":
            if case != "old":
                current[0] = now
            raise ExecutionCoverageGap("previous day")
        return "ok"

    p = NativePortfolio.__new__(NativePortfolio)
    p.session = NS(
        clock=NS(now=lambda: current[0]),
        manifest=NS(
            broker=NS(kind="paper_sim" if case == "paper_sim" else "ibkr"),
            execution_policy=NS(cycle_sessions=["2026-12-29", "2026-12-30"]),
            environment="paper",
        ),
        broker=NS(native=NS(day_start=lambda t: (t - timedelta(hours=5)).date())),
    )
    p.protection_coverage = lambda: []
    p.store = NS(append=lambda *args: None)
    p.stopping = True
    p.market_inputs = None
    p.drain_protection = lambda: None
    if case == "midnight":
        assert p._read_current(read) == "ok" and len(calls) == 2
    else:
        with pytest.raises(ExecutionCoverageGap):
            p._read_current(read)
        assert len(calls) == 1 + int(case == "permanent")


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "before",
        "review",
        "after",
        "context",
        "release",
        "new_state",
        "fees",
        "fills",
        "armed",
        "running",
        "unknown",
        "old_version",
        "different_session",
        "no_checkpoint",
        "no_marker",
        "interleaved",
        "sender",
        "observation",
        "different_decision",
    ],
)
def test_interrupted_decision_receipt(tmp_path, fault):
    """用真实持久日志检验恢复边界。未写不补，已消费只补一次，未知委托保留原缺口。"""
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.deployment.runtime.events_loop import _finish_consumed
    from qrs.storage.event_journal import EventJournal

    now = datetime(2026, 12, 29, 15, 30, tzinfo=UTC)
    config = JournalIdentity(
        deployment_id="interrupt", release_id="v1", strategy_id="rule", created_at=now
    )
    store = EventJournal(config, tmp_path)
    key = "minute:" + now.isoformat()
    day = "2026-12-29"
    store.append(
        "session_authorization",
        dict(terms=dict(session=day, revision=dict(digest="r"))),
        "session:" + day,
    )
    event = store.append(
        "deployment_input",
        dict(event_id=key, decision=dict(input_version="r")),
        "input:" + key,
    )
    context = store.append(
        "strategy_input",
        dict(
            input_version="old" if fault == "old_version" else "r",
            decision_at=now.isoformat(),
        ),
        "context:" + key,
    )
    progress = dict(
        event_id=key,
        session="other" if fault == "different_session" else day,
        source="other" if fault == "review" else event.digest,
        context="other" if fault == "context" else context.digest,
        state=dict(schema=2, boundary=dict(received=47, consumed=47)),
    )
    cp = dict(runtime_identity="runtime", release="v1", fills=["f"], fees=["fee"])
    if fault != "before":
        rows = [
            (
                "decision_record",
                dict(
                    decision_id="a",
                    input_version="r",
                    input_event_id="other"
                    if fault == "different_decision"
                    else "r:" + now.isoformat(),
                    release_id="v1",
                ),
                "decision:a",
            )
        ]
        if fault != "no_marker":
            rows.append(("market_input_state", progress, "consumed:" + key))
        if fault == "interleaved":
            rows.append(("unrelated", {}, None))
        if fault != "no_checkpoint":
            rows.append(("vnpy_checkpoint", cp, "committed:" + key))
        store.append_many(rows)
    if fault == "observation":
        store.append("observation_started", dict(event_id=key), "observe-start:" + key)
    if fault == "after":
        store.append("deployment_complete", dict(event_id=key), "complete:" + key)
    late = dict(cp)
    if fault in ("fees", "fills"):
        late[fault] = []
    if fault == "new_state":
        late.update(runtime_identity="different")
    store.append("vnpy_checkpoint", late)
    store.append(
        "vnpy_shutdown", dict(state="pending" if fault == "running" else "verified")
    )
    log = []

    def known():
        """只有可归属的终态允许核销。"""
        if fault == "unknown":
            raise PermissionError("unknown")

    session = NS(
        manifest=NS(release_id="v2" if fault == "release" else "v1"),
        armed=fault == "armed",
        shutdown_only=fault != "sender",
        kill_switch=NS(status=lambda: NS(state="halted")),
        clock=NS(now=lambda: now),
        require_known_outcomes=known,
        observe=lambda: log.append("fresh"),
    )
    if fault not in {None, "before", "after", "observation"}:
        with pytest.raises(PermissionError):
            _finish_consumed(session, store)
        assert not store.event("complete:" + key)
        return
    for _ in range(2):
        _finish_consumed(session, EventJournal(config, tmp_path))
    receipt = store.event("complete:" + key)
    if fault == "before":
        assert receipt is None
    elif fault == "after":
        assert receipt.payload == {"event_id": key}
    else:
        assert (
            receipt.payload["recovered"]
            and receipt.payload["consumed"] == store.event("consumed:" + key).digest
        )
        assert len(list(store.iter_kind_events({"deployment_complete"}))) == 1
    if fault == "observation":
        assert (
            log == ["fresh"]
            and not store.event("observe-end:" + key).payload["acknowledged"]
        )


@pytest.mark.parametrize(
    "fault",
    [
        "lost",
        "closed",
        "timeout",
        "handshake",
        "market",
        "callback",
        "bad_order",
        "not_paper",
        "switch",
        "live",
        "competing",
        "unknown",
        "clock",
        "changed_port",
        "busy",
        "same",
        "lost_subscriptions",
        "preserved",
    ],
)
def test_carry_reconnect_only_for_bounded_read_failure(fault):
    """直接使用盈透回调，区分回读超时、连接变化、行情占用、控制变化和协议错误。"""
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter

    cfg = dict(
        environment="paper",
        account="DUTEST",
        client_id=971,
        host="127.0.0.1",
        port=4002,
    )
    broker = IBKRBrokerAdapter(
        config=cfg, allow_orders=fault != "not_paper", execution_timezone="US/Eastern"
    )
    session = broker.session
    error = TimeoutError("snapshot")
    if fault == "timeout":
        session.snapshot_failure = error
    elif fault != "handshake":
        code = dict(
            lost_subscriptions=1101,
            competing=10197,
            changed_port=1300,
            preserved=1102,
            busy=326,
        ).get(fault, 1100)
        if fault == "closed":
            session.connectionClosed()
        else:
            session.error(-1, 0, code, "fixture")
        error = RuntimeError(session.failure or "no connection error")
    if fault in {"closed", "lost", "lost_subscriptions"}:
        with pytest.raises(ConnectionError) as failure:
            broker.native.confirmed_executions({}, set())
        assert broker.carry_reconnectable(failure.value)
    if fault == "callback":
        session.callback_invalid = True
    if fault == "market":
        broker.market_stream = object()
    if fault == "bad_order":
        session.failure = "invalid commission"
    if fault == "switch":
        broker.statement_source = lambda *a: []
    if fault == "live":
        broker.config = broker.config.model_copy(update={"environment": "live"})
    if fault == "unknown":
        error.outcome_unknown = True
    if fault == "clock":
        error = RuntimeError("clock")
    if fault == "same":
        session.transport_lost = False
    assert broker.carry_reconnectable(error) == (
        fault in {"lost", "closed", "timeout", "lost_subscriptions"}
    )


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "second",
        "persistent",
        "unknown",
        "denied",
        "changed",
        "kill",
        "stopped",
        "no_lock",
        "late",
        "day",
        "orders",
        "account",
        "contract",
        "preparation",
    ],
)
def test_overnight_revalidate_before_next_grant(monkeypatch, fault):
    """重连同一账户且保留写锁，未核实原票、权限和合约前没有发送能力。"""
    from unittest.mock import Mock

    from qrs.deployment.controls import session_inputs
    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
    from qrs.deployment.runtime.events_loop import _observe_overnight

    now = datetime(2026, 12, 30, 4, tzinfo=UTC)
    opened = now + timedelta(hours=10)
    history = []
    revoked = False

    def check(*a, **kw):
        """每次等待之后重新核实控制链。"""
        if revoked:
            raise PermissionError("revoked")
        return {"prior": 2 if fault == "changed" else 1}

    monkeypatch.setattr(session_inputs, "checked_cycle", check)

    def wait(delay):
        """模拟维护、人工撤权或错过开盘。"""
        nonlocal revoked, now
        history.append("wait")
        now = opened if fault == "late" else now + timedelta(seconds=delay)
        revoked = fault == "denied"

    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter
    from qrs.data.instruments.subscription import InstrumentSubscription

    instrument = InstrumentSubscription(instrument_id="A.SMART", symbol="A", con_id=4)

    def make(*a):
        """每次新会话使用原客户号，控制证据不从旧会话复制。"""
        history.append("new")
        assert s._writer is writer
        new = NS(
            adapter_id="ibkr",
            market_stream=None,
            market_reader=None,
            config=NS(client_id=187),
            session=NS(),
            instruments={
                "A": instrument.model_copy(update={"liquid_hours": "other date"})
            },
            carry_reconnectable=lambda e: isinstance(e, ConnectionError),
            same_carry=lambda prior: fault != "account",
            symbol_spec=lambda symbol: "wrong" if fault == "contract" else "same",
            account_snapshot=lambda: NS(account_id="digest"),
            bind_account_history=lambda *args: history.append("bind"),
            disconnect=lambda: history.append("closed"),
        )

        def connect():
            """未核清之前拦截任何潜在下单。"""
            assert s._recovering_transport
            with pytest.raises(PermissionError, match="重连"):
                s._authorize_order(object(), now)
            if fault == "persistent" or fault == "second" and history.count("new") == 1:
                raise ConnectionError("offline")
            history.append("connected")

        new.connect = connect
        new.verify_carry_contracts = lambda old, specs: (
            IBKRBrokerAdapter.verify_carry_contracts(new, old, specs)
        )
        return new

    writer = object()
    s = BrokerDeploymentSession.__new__(BrokerDeploymentSession)
    s.manifest = NS(
        deployment_id="demo",
        account_digest="digest",
        broker=NS(kind="ibkr"),
        environment="paper",
        execution_policy=NS(cycle_sessions=["a", "b"], allow_order_submission=True),
        create_broker=make,
    )
    s.database = s.settings = s.registry = object()
    s.clock = NS(now=lambda: now)
    s._writer = None if fault == "no_lock" else writer
    s.shared_owner = None
    s.shutdown_only = False
    s.armed = True
    s.session_grant = dict(cycle={"prior": 1})
    s.kill_switch = NS(blocked=fault == "kill", epoch=1)
    s.broker = NS(
        adapter_id="ibkr",
        market_stream=None if fault != "preparation" else object(),
        market_reader=None,
        session=NS(),
        instruments={"A": instrument},
        carry_reconnectable=lambda e: fault != "unknown",
        disconnect=lambda: history.append("closed"),
    )
    s.require_known_outcomes = Mock(
        side_effect=PermissionError("unknown") if fault == "orders" else None
    )

    def observe():
        """由同一组合对象回读持仓和原票。"""
        history.append("observe")
        if history.count("observe") == 1:
            raise ConnectionError("transport")
        assert s._recovering_transport and s._writer is writer

    runtime = NS(
        stopping=fault != "day",
        market_inputs=None,
        gateway=NS(specs={"A": "same"}),
        observe_carry=observe,
    )
    store = NS(append=lambda name, row: history.append(row["state"]))
    stop = NS(wait=wait, is_set=lambda: fault == "stopped" and "wait" in history)
    if fault in {"", "second"}:
        _observe_overnight(s, runtime, store, stop, opened)
        assert history[-1] == "verified" and history.count("observe") == 2
        assert history.count("new") == 1 + int(fault == "second")
        assert not s._recovering_transport and s._writer is writer
    else:
        with pytest.raises(
            (PermissionError, ConnectionError, InterruptedError, TimeoutError)
        ):
            _observe_overnight(s, runtime, store, stop, opened)
        assert "verified" not in history and history.count("new") <= 20
        if fault not in {"persistent", "account", "contract"}:
            assert "new" not in history
