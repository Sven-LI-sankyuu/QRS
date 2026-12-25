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
    account = DirectAccount(
        Settings(tmp_path / "backend", tmp_path / "storage"),
        AccountProfile(
            environment="paper",
            account_digest=hashlib.sha256(b"account").hexdigest()[:20],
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
                    account_id="account",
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
