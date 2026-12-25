"""真实本机模拟订单、短票归属、停止和权限互不依赖策略。"""

import hashlib
from datetime import UTC, datetime, timedelta
from threading import Event, Thread

import pytest

from qrs.brokers.accounts.direct import AccountProfile, DirectAccount
from qrs.brokers.contracts import BrokerQuote
from qrs.brokers.orders.manual import Command, ManualControl
from qrs.config import Settings


@pytest.fixture
def control(tmp_path):
    """只创建模拟账户和控制入口。"""
    now = datetime.now(UTC)
    spec = dict(
        contract_size=1, volume_min=1, volume_step=1, price_tick=".01", currency="USD"
    )
    symbols = {k: dict(spec, symbol=k) for k in "ABC"}
    account_id = "fixture-" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    account = DirectAccount(
        Settings(tmp_path / "backend", tmp_path / "storage"),
        AccountProfile(
            environment="paper",
            account_digest=hashlib.sha256(account_id.encode()).hexdigest()[:20],
            operator="test",
            writable=True,
            history_start=now - timedelta(minutes=1),
            expires_at=now + timedelta(hours=1),
            quantity_limit=20,
            symbols=tuple(symbols),
            risk_limits=dict(max_order_notional=5000, require_currency_cash=True),
            broker=dict(
                kind="paper_sim",
                parameters=dict(
                    database=str(tmp_path / "paper.db"),
                    symbols=symbols,
                    account_id=account_id,
                ),
            ),
        ),
    )
    with account.connected(claim=True):
        for symbol in symbols:
            account.broker.process_quote(
                BrokerQuote(
                    symbol=symbol, bid=99, ask=100, observed_at=datetime.now(UTC)
                )
            )
        account.enable(account.kill_switch.sequence())
        yield ManualControl(account)


def command(identity, action, **kw):
    """默认短时有效。"""
    return Command(
        id=identity,
        action=action,
        deadline=datetime.now(UTC) + timedelta(seconds=30),
        **kw,
    )


def test_direct(control):
    """无策略买入、持仓、同票修改、撤单、停单后减仓和清仓。"""
    for sym in "ABC":
        req = command("buy" + sym, "buy", symbol=sym, price=100, quantity=10)
        r = control.execute(req)
        assert r["state"] == "filled" and control.execute(req) == r
    with pytest.raises(ValueError, match="冲突"):
        control.execute(req.model_validate({**req.model_dump(), "price": 101}))
    assert control.account.reconcile()["positions"] == dict.fromkeys("ABC", "10")
    r = control.execute(command("rest", "buy", symbol="A", quantity=1, price=90))
    assert r["state"] == "open"
    receipt = control.execute(
        command("modify", "replace", target=r["current_client"], price=92)
    )
    assert receipt["orders"][0]["order_id"] == r["orders"][0]["order_id"]
    canceled = control.execute(command("cancel", "cancel", target=r["current_client"]))
    assert canceled["state"] == "canceled"
    prices = dict.fromkeys("ABC", 99)
    r = control.execute(
        command("trim", "trim", prices=prices, fraction=".5", resume=True)
    )
    assert (
        r["state"] == "completed"
        and r["resumed"]
        and control.account.reconcile()["positions"] == dict.fromkeys("ABC", "5")
    )
    stop = command("stop", "halt")
    assert control.execute(stop)["halted"]
    seq = control.account.kill_switch.sequence()
    control.execute(stop)
    assert control.account.kill_switch.sequence() == seq
    with pytest.raises(PermissionError):
        control.execute(command("forbidden", "buy", symbol="A", price=100, quantity=1))
    flat = control.execute(command("flat", "flatten", prices=prices))
    assert flat["state"] == "completed" and not control.account.broker.positions()
    assert control.state()["halted"] and control.paused


def test_stop_preempts_slow_read(control, monkeypatch):
    """模拟卡住整户调用，收到停单后旧请求不能抵达券商。"""
    started, release = Event(), Event()
    broker = control.account.broker
    read = broker.account_snapshot

    def slow():
        """真实持仓读取前阻塞，直到测试发出正式停单。"""
        started.set()
        assert release.wait(5)
        return read()

    monkeypatch.setattr(broker, "account_snapshot", slow)
    errors = []

    def buy():
        """用下单线程验证停止时序。"""
        try:
            control.execute(command("first", "buy", symbol="A", quantity=1, price=100))
        except PermissionError as error:
            errors.append(error)

    thread = Thread(target=buy)
    thread.start()
    assert started.wait(3)
    control.execute(command("halt", "halt"))
    release.set()
    thread.join(3)
    assert errors and not broker.positions() and not broker.open_orders()


def test_halt_retains_exit_and_newer_veto(control):
    """普通挂单撤销，退出保留，旧序号不能恢复，独立停单与重投分开。"""
    a = control.account
    control.execute(command("buy", "buy", symbol="A", price=100, quantity=5))
    control.execute(command("exit", "sell", symbol="A", price=110, quantity=2))
    control.execute(command("other", "buy", symbol="B", price=90, quantity=1))
    a.kill_switch.halt("risk", "daily_loss_limit")
    seq = a.kill_switch.sequence()
    stop = command("stop2", "halt")
    r = control.execute(stop)
    assert r["sequence"] == seq + 1 and a.kill_switch.status().reason == "risk"
    assert control.execute(stop) == r
    remaining = a.broker.open_orders()
    assert len(remaining) == 1 and remaining[0].request.reduce_only
    with pytest.raises(PermissionError):
        control.execute(command("old", "enable", sequence=seq))
    assert control.state()["halted"]


def test_trim_and_persistent_pause(control):
    """减仓后重新装配控制入口，不能复活已失效的继续命令。"""
    control.execute(command("buy", "buy", symbol="A", price=100, quantity=5))
    before = control.execute(command("stale", "pause"))
    trimmed = control.execute(
        command("once", "trim", prices={"A": 99}, fraction=".5", resume=True)
    )
    assert trimmed["state"] == "completed" and not trimmed.get("resumed")
    assert control.account.reconcile()["positions"] == {"A": "3"}
    new = ManualControl(control.account)
    assert new.paused
    with pytest.raises(PermissionError):
        new.execute(command("revive", "continue", sequence=before["revision"]))
    assert new.paused


def test_refresh_partial_fill(control):
    """部分成交只取已成交数量，回报更新原指令，重复投递不会再下单。"""
    broker = control.account.broker
    req = command("partial", "buy", symbol="A", quantity=3, price=95)
    receipt = control.execute(req)
    assert receipt["state"] == "open"
    for count, expected in [(1, "partially_filled"), (2, "filled")]:
        broker.process_quote(
            BrokerQuote(
                symbol="A",
                bid=94,
                ask=95,
                available_volume=count,
                observed_at=datetime.now(UTC),
            )
        )
        control.refresh()
        assert control.execute(req)["state"] == expected
    assert len(broker.order_history()) == 1 and control.account.reconcile()[
        "positions"
    ] == {"A": "3"}


def test_disk_busy_veto(control):
    """锁住写账本后仍能立即否决，写入成功前不可报告持久化完成。"""
    import sqlite3
    import time

    with sqlite3.connect(control.account.database) as db:
        db.execute("BEGIN IMMEDIATE")
        result = []
        task = Thread(
            target=lambda: result.append(control.execute(command("busy", "halt")))
        )
        task.start()
        until = time.monotonic() + 1
        while not control.account.kill_switch.blocked and time.monotonic() < until:
            time.sleep(0.001)
        assert control.account.kill_switch.blocked and not result
        db.commit()
    task.join(3)
    assert result[0]["state"] == "halted"


def test_missing_statement_delays_resume(control, monkeypatch):
    """持仓已变但成交流水晚到时保持暂停，补证后只恢复一次。"""
    broker = control.account.broker
    control.execute(command("entry1", "buy", symbol="A", price=100, quantity=6))
    original = broker.fetch_statement_entries
    monkeypatch.setattr(broker, "fetch_statement_entries", lambda start, end: [])
    request = command("reduce", "trim", prices={"A": 99}, fraction=".5", resume=True)
    out = control.execute(request)
    assert control.paused and out["state"] == "awaiting_statements"
    assert control.account.reconcile()["positions"] == {"A": "3"}
    monkeypatch.setattr(broker, "fetch_statement_entries", original)
    control.refresh()
    assert control.execute(request)["resumed"] and not control.paused
    assert len(broker.order_history()) == 2


def test_later_veto_blocks_resume(control, monkeypatch):
    """等待组合最后一笔时的新停单优先于旧恢复。"""
    broker = control.account.broker
    control.execute(command("entry2", "buy", symbol="A", price=100, quantity=6))
    out = control.execute(
        command("reduce", "trim", prices={"A": 102}, fraction=".5", resume=True)
    )
    assert control.paused and out["state"] == "pending"
    control.execute(command("halt2", "halt"))
    broker.process_quote(
        BrokerQuote(symbol="A", bid=103, ask=104, observed_at=datetime.now(UTC))
    )
    control.refresh()
    assert control.receipt("reduce")["state"] == "completed"
    assert control.paused and control.state()["halted"]


def test_immediate_halt_ack(control):
    """持久化被阻塞时，发起方能立刻核查临时受理和重复请求。"""
    import sqlite3

    started = Event()
    replies = []
    stop = command("slow-disk", "halt")

    def accept(result):
        """在持锁期间核验非持久回执。"""
        replies.append(result)
        started.set()

    with sqlite3.connect(control.account.database) as db:
        db.execute("BEGIN IMMEDIATE")
        task = Thread(target=control.execute, args=(stop, accept))
        task.start()
        assert started.wait(1)
        assert replies[0]["state"] == "inhibited"
        assert replies[0]["pending_persistence"] and replies[0]["halted"]
        assert control.receipt(stop.id) == control.execute(stop) == replies[0]
        with pytest.raises(ValueError):
            control.execute(stop.model_copy(update={"reason": "different"}))
        db.commit()
    task.join(3)
    receipt = control.receipt(stop.id)
    assert receipt["state"] == "halted" and not receipt["pending_persistence"]
    assert receipt["inhibited_ns"] == replies[0]["inhibited_ns"]
    control.execute(command("fresh", "enable", sequence=receipt["sequence"]))
    assert control.execute(stop) == receipt and not control.state()["halted"]


def test_instant_fill_still_needs_statement(control, monkeypatch):
    """即时全成的单子仍须对到真实流水，不能只复核曾经为挂单的请求。"""
    broker = control.account.broker
    entries = broker.fetch_statement_entries
    monkeypatch.setattr(broker, "fetch_statement_entries", lambda *args: [])
    receipt = control.execute(
        command("instant", "buy", symbol="B", quantity=2, price=100)
    )
    assert receipt["state"] == "filled" and receipt["unreconciled"]
    control.refresh()
    assert control.receipt("instant")["state"] == "awaiting_statements"
    monkeypatch.setattr(broker, "fetch_statement_entries", entries)
    control.refresh()
    assert control.receipt("instant")["unreconciled"] == []
    assert control.receipt("instant")["state"] == "filled"


def test_stop_before_boundary_keeps_verified_exit(control, monkeypatch):
    """在最后可撤回点拦截买入后仍可卖出原仓，未写出的订单不能卡住回执。"""
    control.execute(command("held", "buy", symbol="B", quantity=2, price=100))
    account = control.account
    arrived, release = Event(), Event()
    permit = account.kill_switch.permit

    def delayed(start, *, reduction):
        """只挂起这一笔新增风险，保留真实门禁。"""
        if not reduction:
            arrived.set()
            assert release.wait(5)
        permit(start, reduction=reduction)

    monkeypatch.setattr(account.kill_switch, "permit", delayed)

    def buy():
        """从独立调用线程等待停单。"""
        with pytest.raises(PermissionError, match="account_control_changed"):
            control.execute(command("queued", "buy", symbol="A", quantity=1, price=100))

    task = Thread(target=buy)
    task.start()
    assert arrived.wait(3)
    stopped = control.execute(command("veto", "halt"))
    release.set()
    task.join(5)
    assert not task.is_alive()
    receipt = control.receipt("queued")
    assert (
        receipt["state"] == "incomplete"
        and receipt["returned_ns"] > stopped["inhibited_ns"]
    )
    assert account.submission_phase(receipt["current_client"]) == "retired_before_send"
    assert account.armed and account.kill_switch.blocked
    assert account.reconcile()["positions"] == {"B": "2"}
    result = control.execute(command("safe-exit", "flatten", prices={"B": 99}))
    assert result["state"] == "completed" and not account.broker.positions()
    assert control.state()["halted"]


def test_review_recovers_receipts_but_not_authority(control, monkeypatch):
    """复核与停单持久化连续失败。恢复后按原票核销，不丢任务或自动启用。"""
    account = control.account
    switch = account.kill_switch
    result = control.execute(command("fill", "buy", symbol="A", quantity=1, price=100))
    assert result["unreconciled"]
    seq = switch.sequence()

    def fault(*args, **kwargs):
        """在实际收件和停单入口注入一次故障。"""
        raise OSError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(account.broker, "fetch_statement_entries", fault)
        patch.setattr(switch, "halt", fault)
        control.review()
        state = control.state()
        assert state["halted"] and state["pending_persistence"]
        assert state["review_error"] == "OSError" and switch.sequence() == seq
    control.review()
    state = control.state()
    assert state["halted"] and not state["pending_persistence"]
    assert state["sequence"] == seq + 1
    assert control.receipt("fill")["unreconciled"] == []
    with pytest.raises(PermissionError, match="复核故障"):
        control.execute(command("early", "enable", sequence=state["sequence"]))
    control.review()
    assert control.state()["review_error"] is None and control.state()["halted"]
    assert account.reconcile()["positions"] == {"A": "1"}
    control.execute(command("approved", "enable", sequence=state["sequence"]))
    assert not control.state()["halted"]


def test_resume_cannot_clear_local_veto_during_reconciliation(control, monkeypatch):
    """在查询账户期间先到达本地、尚未写入磁盘的第二次停单优先。"""
    account = control.account
    stopped = control.execute(command("before", "halt"))
    read = account.reconcile

    def during():
        """保留持久序号，让本地否决先于恢复事务生效。"""
        result = read()
        account.kill_switch.inhibit()
        return result

    monkeypatch.setattr(account, "reconcile", during)
    with pytest.raises(PermissionError, match="停单序号"):
        control.execute(command("old", "enable", sequence=stopped["sequence"]))
    assert account.kill_switch.blocked
    assert account.kill_switch.status().state == "halted"
    assert control.state()["sequence"] == stopped["sequence"]


def test_supervisor_checks_existing_stop_without_new_veto(control):
    """管家确认已停单时保留原序号，主动停单和风控仍使旧恢复失效。"""
    switch = control.account.kill_switch
    state = switch.halt("strategy_session_stopping")
    seq = switch.sequence()
    assert switch.halt("disarm", operator="supervisor", ensure_only=True) == state
    assert switch.sequence() == seq
    for flags in (
        dict(explicit=True),
        dict(command_id="manual"),
        dict(trigger_source="daily_loss_limit"),
    ):
        with pytest.raises(ValueError):
            switch.halt("disarm", ensure_only=True, **flags)
    switch.halt("manual", explicit=True)
    switch.halt("disarm", ensure_only=True)
    assert switch.sequence() == seq + 1 and switch.status() == state
    control.execute(command("enable-new", "enable", sequence=seq + 1))
    switch.halt("disarm", ensure_only=True)
    assert switch.status().state == "halted" and switch.sequence() == seq + 3


@pytest.mark.parametrize("timing", ["before", "after", "unrelated"])
def test_statement_revision_at_native_write(control, monkeypatch, timing):
    """从账户预算到 IBKR 原生边界注入反证，仅替换网络传输并计数。"""
    import sqlite3
    from contextlib import closing
    from decimal import Decimal
    from unittest.mock import Mock

    pytest.importorskip("ibapi")
    from qrs.brokers.accounts import evidence
    from qrs.brokers.adapters.ibkr.vnpy_order_execution import (
        PreparedOrder,
        VnpyIbkrOrderExecutor,
    )
    from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus

    account = control.account
    broker = account.broker
    account.limits = account.limits.model_copy(
        update={"max_daily_buy_equity_fraction": Decimal(".10")}
    )
    with closing(sqlite3.connect(account.database)) as db:
        evidence.initialize(db)
    api = Mock()
    executor = VnpyIbkrOrderExecutor(api, {})
    at = datetime.now(UTC)

    def inject():
        """同库独立提交，在原生写入时也能取得数据库锁。"""
        day = at if timing != "unrelated" else at - timedelta(days=2)
        with closing(sqlite3.connect(account.database, timeout=0.1)) as db, db:
            evidence.record(
                db,
                "revision",
                day - timedelta(seconds=1),
                day + timedelta(seconds=1),
                "conflict",
                "revision",
                at,
                None,
            )

    def daily(start, end):
        """读取本测试新建的空账户。"""
        with closing(sqlite3.connect(account.database)) as db:
            evidence.bind(
                account.database, start, end, evidence.version(db, start, end)
            )
        return []

    def transmit(*args):
        """只记录跨过原生发送边界后的调用。"""
        if timing == "after":
            inject()

    def submit(request, ready):
        """在最终核验后进入真实的 send_prepared 和 cross_boundary。"""
        assert ready()
        if timing != "after":
            inject()
        key = request.client_order_id
        executor.send_prepared(
            PreparedOrder(key, dict(order_id=42, order_ref=key), Mock(), Mock())
        )
        return BrokerOrderStatus(order_id="7:42", request=request, state="open")

    api.client.placeOrder.side_effect = transmit
    monkeypatch.setattr(broker, "adapter_id", "ibkr")
    read_snapshot = broker.account_snapshot
    monkeypatch.setattr(
        broker,
        "account_snapshot",
        lambda: read_snapshot().model_copy(
            update={"account_id": account.manifest.account_digest}
        ),
    )
    monkeypatch.setattr(broker, "fetch_statement_entries", daily)
    monkeypatch.setattr(broker, "submit_checked", submit, raising=False)
    req = BrokerOrderRequest(
        client_order_id="buy-current",
        symbol="A",
        side="buy",
        order_type="limit",
        quantity=1,
        limit_price=100,
    )
    if timing == "before":
        with pytest.raises(evidence.EvidenceChanged):
            account.submit_order(req)
        assert account.submission_phase(req.client_order_id) == "retired_before_send"
        assert account.submit_order(req).broker_status == "not_submitted"
        api.client.placeOrder.assert_not_called()
    else:
        assert account.submit_order(req) == account.submit_order(req)
        assert api.client.placeOrder.call_count == 1


def test_receipt_while_ledger_busy(control):
    """写锁未释放时，热入口可查受理和限制，券商调用必须等持久化。"""
    import sqlite3
    from contextlib import closing
    from unittest.mock import patch

    account = control.account
    cmd = command("busy-limit", "buy", symbol="A", quantity=1, price=100)
    acknowledged, final = Event(), []
    with (
        closing(sqlite3.connect(account.database)) as db,
        patch.object(
            account.broker, "submit_order", wraps=account.broker.submit_order
        ) as send,
    ):
        db.execute("BEGIN IMMEDIATE")
        worker = Thread(
            target=lambda: final.append(
                control.execute(cmd, lambda _: acknowledged.set())
            )
        )
        worker.start()
        try:
            assert acknowledged.wait(1)
            first = control.receipt(cmd.id)
            assert (
                first["state"] == "accepted"
                and first["pending_persistence"]
                and not first["halted"]
            )
            assert control.execute(cmd) == first
            with pytest.raises(ValueError, match="冲突"):
                control.execute(cmd.model_copy(update={"symbol": "B"}))
            assert not send.called
        finally:
            db.rollback()
            worker.join(5)
        assert len(final) == 1 and send.call_count == 1
        assert control.receipt(cmd.id) == final[0]
        assert (
            final[0]["state"] == "filled"
            and final[0]["persisted_ns"] >= first["received_ns"]
        )


def test_continue_requires_verified_reduction(control):
    """部分减仓仍有在途时禁止单独继续，持仓和账本核实后才能恢复。"""
    c = control
    b = c.account.broker
    c.execute(command("b", "buy", symbol="A", quantity=9, price=100))
    c.execute(command("p", "pause"))
    b.process_quote(
        BrokerQuote(
            symbol="A",
            bid=99,
            ask=100,
            available_volume=1,
            observed_at=datetime.now(UTC),
        )
    )
    result = c.execute(command("t", "trim", fraction=".5", prices={"A": 99}))
    assert result["initial"] == {"A": "9"} and result["targets"] == {"A": "5"}
    assert c.paused and c.account.reconcile()["positions"] == {"A": "8"}
    with pytest.raises(PermissionError):
        c.execute(command("premature", "continue", sequence=c.revision))
    assert c.paused
    b.process_quote(
        BrokerQuote(
            symbol="A",
            bid=99,
            ask=100,
            available_volume=3,
            observed_at=datetime.now(UTC),
        )
    )
    c.refresh()
    assert c.receipt("t")["state"] == "completed" and c.paused
    c.execute(command("done", "continue", sequence=c.revision))
    assert not c.paused and c.account.reconcile()["positions"] == {"A": "5"}


def test_halt_invalidates_paused_revision(control):
    """即使人工重新启用账户，停单前生成的继续请求也不能恢复策略。"""
    pause = control.execute(command("p", "pause"))
    stopped = control.execute(command("stop", "halt"))
    control.execute(command("enable", "enable", sequence=stopped["sequence"]))
    with pytest.raises(PermissionError):
        control.execute(command("old", "continue", sequence=pause["revision"]))
    assert control.paused


def test_abort_before_manual_handoff(control, monkeypatch):
    """受理后读取风险证据时中止，末次检查必须在交给客户端之前生效。"""
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    account = control.account
    broker = account.broker
    started, release = Event(), Event()
    read = broker.account_snapshot

    def slow():
        """单次阻塞，给中止指令留下可复现的执行窗口。"""
        started.set()
        assert release.wait(4)
        return read()

    monkeypatch.setattr(broker, "account_snapshot", slow)
    buy = command("before", "buy", symbol="A", quantity=2, price=100)
    abort = command("stop-buy", "abort", target=buy.id)
    with ThreadPoolExecutor(2) as pool:
        sent = pool.submit(control.execute, buy)
        try:
            assert started.wait(2)
            stop = pool.submit(control.execute, abort)
            end = monotonic() + 2
            while buy.id not in control.aborted and monotonic() < end:
                sleep(0.002)
            assert buy.id in control.aborted
        finally:
            release.set()
        assert sent.result(3)["state"] == "aborted"
        assert stop.result(3)["state"] == "aborted"
    assert not broker.order_history() and not broker.positions()
    assert account.armed and not control.state()["halted"]
    assert control.execute(buy)["state"] == "aborted"
    assert control.execute(abort)["state"] == "aborted"
    assert (
        control.execute(command("next", "buy", symbol="A", quantity=1, price=100))[
            "state"
        ]
        == "filled"
    )


def test_abort_partial_basket_preserves_fills(control):
    """只中止剩余减仓，已成交一股必须对上原件，不能自动补回或恢复策略。"""
    account = control.account
    b = account.broker
    control.execute(command("start", "buy", symbol="A", quantity=8, price=100))
    trim = command("reduce", "trim", prices={"A": 100}, fraction=".5", resume=True)
    original = control.execute(trim)
    assert original["state"] == "pending" and original["targets"] == {"A": "4"}
    b.process_quote(
        BrokerQuote(
            symbol="A",
            bid=100,
            ask=101,
            available_volume=1,
            observed_at=datetime.now(UTC),
        )
    )
    result = control.execute(command("stop", "abort", target=trim.id))
    assert (
        result["orders"][0]["state"] == "canceled"
        and result["orders"][0]["filled_quantity"] == "1"
    )
    control.refresh()
    assert not b.open_orders() and account.reconcile()["positions"] == {"A": "7"}
    prior = control.execute(trim)
    assert (
        prior["state"] == "aborted"
        and not prior["unreconciled"]
        and not prior.get("resumed")
    )
    assert control.paused
    control.execute(command("go", "continue", sequence=control.revision))
    assert not control.paused and len(b.order_history()) == 2


@pytest.mark.parametrize(
    "action", ["buy", "sell", "replace", "cancel", "trim", "flatten"]
)
def test_lost_reply_by_original_client(control, monkeypatch, action):
    """模拟券商已受理、原回执丢失。只读核清原票不会重复执行或恢复授权。"""
    c = control
    a = c.account
    broker = a.broker
    qty = 4
    if action in {"sell", "trim", "flatten"}:
        c.execute(command("held", "buy", symbol="A", price=100, quantity=qty))
    if action in {"cancel", "replace"}:
        earlier = c.execute(command("rest", "buy", symbol="A", price=95, quantity=qty))
        target = earlier["current_client"]
        args = (
            dict(target=target, price=100)
            if action == "replace"
            else dict(target=target)
        )
    elif action in {"trim", "flatten"}:
        args = dict(prices={"A": 99})
        if action == "trim":
            args.update(fraction=".5", resume=True)
    else:
        args = dict(symbol="A", quantity=qty, price=100 if action == "buy" else 99)
    b = command("lost", action, **args)
    method = "cancel_order" if action == "cancel" else "submit_order"
    send = getattr(broker, method)
    sent = []

    def lost(request):
        """先完成对端写入，故意不返回。"""
        sent.append(send(request))
        raise TimeoutError("lost response")

    monkeypatch.setattr(broker, method, lost)
    with pytest.raises(TimeoutError):
        c.execute(b)
    assert not a.armed and c.state()["halted"]
    with pytest.raises(PermissionError, match="unknown"):
        a.require_known_outcomes()
    raw = c.receipt(b.id)
    assert raw["state"] == "incomplete" and raw["current_client"]
    client = raw["current_client"]
    if action == "buy":
        with monkeypatch.context() as missing:
            missing.setattr(broker, "lookup_submission", lambda *args: None)
            with pytest.raises(ValueError, match="仍未知"):
                c.status(client)
        with pytest.raises(PermissionError, match="unknown"):
            a.require_known_outcomes()
    fact = c.status(client)
    assert fact.state == ("canceled" if action == "cancel" else "filled")
    assert c.status(client) == fact
    assert len(sent) == 1 and not broker.open_orders()
    a.require_known_outcomes()
    c.refresh()
    after = c.receipt(b.id)
    assert (
        not after.get("unreconciled")
        and after["orders"][0]["order_id"] == fact.order_id
    )
    assert after["state"] == (
        "completed" if action in {"trim", "flatten"} else fact.state
    )
    assert not after.get("resumed") and c.state()["halted"]
    assert c.execute(b) == after and len(sent) == 1


@pytest.mark.parametrize("change", ["cash", "order", "stale"])
def test_payment_change_before_write(control, monkeypatch, change):
    """用客户端就绪回调前的余额、订单或时间变化检验最后一次付款复核。"""
    from qrs.brokers.accounts.evidence import EvidenceChanged
    from qrs.brokers.contracts import BrokerOrderRequest

    broker = control.account.broker
    snapshot = broker.account_snapshot
    submit = broker.submit_order

    def guarded(request, ready):
        """原币风控完成后、模拟券商接收前插入一条相反事实。"""
        if change == "order":
            submit(
                BrokerOrderRequest(
                    client_order_id="other",
                    symbol="B",
                    side="buy",
                    quantity=1,
                    order_type="limit",
                    limit_price=90,
                )
            )
        else:
            observed = snapshot()
            delta = (
                {"cash_by_currency": {"USD": 0}}
                if change == "cash"
                else {"observed_at": observed.observed_at - timedelta(minutes=2)}
            )
            monkeypatch.setattr(
                broker, "account_snapshot", lambda: observed.model_copy(update=delta)
            )
        if ready():
            return submit(request)
        pytest.fail("应明确拒绝已变化的付款证据")

    monkeypatch.setattr(broker, "submit_checked", guarded, raising=False)
    with pytest.raises(EvidenceChanged, match="payment_facts_changed"):
        control.execute(command("changed", "buy", symbol="A", price=100, quantity=1))
    client = control.receipt("changed")["current_client"]
    assert control.account.submission_phase(client) == "retired_before_send"
    assert [o.request.client_order_id for o in broker.order_history()] == (
        ["other"] if change == "order" else []
    )
