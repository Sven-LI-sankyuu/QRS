"""用原生组合引擎与真实模拟账本核对部分成交、同票修改、重启和能力拒绝。"""

from datetime import timedelta

import pytest
from support.replay_fixtures import ManagedCore, quote

from qrs.brokers.orders.intent import OrderIntent
from qrs.deployment.runtime.events_loop import DeploymentEvent


def test_native_partial_protection_and_recovery(runtime_factory, monkeypatch, tmp_path):
    """10秒保护改成100秒，原期限后仍有效，重启不重复成交或回调。"""
    pytest.importorskip("vnpy_sqlite")
    from vnpy.trader import engine as trader

    from qrs.deployment.runtime.vnpy import portfolio
    from qrs.strategy.adapters.vnpy.signals import SignalPortfolio

    class ProtectedStrategy(SignalPortfolio):
        """公开样本只在模拟账户中使用显式能力。"""

        rule_factory = staticmethod(ManagedCore)
        required_order_types = ("limit", "stop", "market")
        requires_order_modification = True

    state = tmp_path / "native"
    (state / ".vntrader").mkdir(parents=True)
    monkeypatch.chdir(state)
    monkeypatch.setattr(portfolio, "TRADER_DIR", state)
    monkeypatch.setattr(trader, "TRADER_DIR", state)
    fixture = runtime_factory(ManagedCore())
    session = fixture.session
    session.manifest = session.manifest.model_copy(update={"symbols": ("A",)})
    broker = session.broker
    caps = broker.capabilities()
    with monkeypatch.context() as missing:
        missing.setattr(
            broker,
            "capabilities",
            lambda: caps.model_copy(update={"order_types": ("limit", "market")}),
        )
        with pytest.raises(ValueError, match="订单能力"):
            portfolio.NativePortfolio(ProtectedStrategy, session, fixture.store)
        assert not broker.open_orders() and not broker.positions()
    host = portfolio.NativePortfolio(ProtectedStrategy, session, fixture.store)

    def advance(seconds, volume, kind=None):
        """推进真实模拟报价及原生事件队列。"""
        at = fixture.clock.now() + timedelta(seconds=seconds)
        fixture.clock.advance(at)
        broker.process_quote(quote("A", at=at, volume=volume))
        decision = (
            dict(
                signal_at=at,
                available_at=at,
                input_version="v1",
                features={"kind": kind},
            )
            if kind
            else None
        )
        host.process(DeploymentEvent(event_id=at.isoformat(), decision=decision))

    try:
        advance(0, 2, "buy")
        advance(1, 2)
        advance(1, 0)
        assert host.strategy.rule.quantity == 2
        advance(1, 2)
        advance(1, 0)
        (stop,) = broker.open_orders()
        assert stop.request.order_type == "stop" and stop.request.quantity == 4
        assert host.protection_coverage() == [
            dict(symbol="A", owned="4.0", covered="4", confirmed=True)
        ]
        reports = host.strategy.rule.order_reports
        host.release_resources()
        host = portfolio.NativePortfolio(ProtectedStrategy, session, fixture.store)
        assert (
            host.strategy.rule.order_reports == reports
            and host.strategy.rule.quantity == 4
        )
        advance(11, 0)
        assert [o.order_id for o in broker.open_orders()] == [stop.order_id]
        advance(1, 4, "trim")
        advance(1, 4)
        (reduced,) = broker.open_orders()
        assert reduced.order_id == stop.order_id and reduced.request.quantity == 2
        assert host.strategy.rule.quantity == broker.positions()[0].quantity == 2
        assert host.protection_coverage()[0]["confirmed"]
        observed = host.gateway.reported.pop(stop.order_id)
        assert not host.protection_coverage()[0]["confirmed"]
        host.gateway.reported[stop.order_id] = observed
        advance(1, 4, "exit")
        advance(1, 4)
        advance(1, 4)
        assert not broker.positions() and not broker.open_orders()
        assert (
            host.strategy.rule.quantity == 0 and broker.account_snapshot().cash == 1000
        )
    finally:
        host.close()
        session.disconnect()


@pytest.fixture
def partial_native(runtime_factory, monkeypatch, tmp_path):
    """构造通过正式有限输入入口提交四股、成交两股并建立保护的独立发布。"""
    pytest.importorskip("vnpy_sqlite")
    from pydantic import create_model
    from vnpy.trader import engine as trader

    from qrs.deployment.runtime import events_loop
    from qrs.deployment.runtime.vnpy import portfolio
    from qrs.strategy.adapters.vnpy.signals import SignalPortfolio

    class ProtectedStrategy(SignalPortfolio):
        """按每笔股数维护同票止损。"""

        rule_factory = staticmethod(ManagedCore)
        required_order_types = ("limit", "stop", "market")
        requires_order_modification = True

    state = tmp_path / "native"
    (state / ".vntrader").mkdir(parents=True)
    monkeypatch.chdir(state)
    monkeypatch.setattr(portfolio, "TRADER_DIR", state)
    monkeypatch.setattr(trader, "TRADER_DIR", state)
    fixture = runtime_factory(ManagedCore())
    session, clock = fixture.session, fixture.clock
    session.disconnect()
    session.manifest = session.manifest.model_copy(update={"symbols": ("A",)})
    monkeypatch.setattr(
        events_loop,
        "get_strategy",
        lambda key: (None, ProtectedStrategy, create_model("Parameters")),
    )
    monkeypatch.setattr(events_loop, "BrokerDeploymentSession", lambda *args: session)

    def records():
        """模拟实际时间推进，避免给策略提供未来报价。"""
        for n, volume in enumerate([2, 2, 0]):
            at = clock.now() + timedelta(seconds=bool(n))
            clock.advance(at)
            decision = (
                dict(
                    signal_at=at,
                    available_at=at,
                    input_version="v1",
                    features={"kind": "buy"},
                )
                if n == 0
                else None
            )
            yield DeploymentEvent(
                event_id=str(n),
                quotes=(quote("A", at=at, volume=volume),),
                decision=decision,
            ).model_dump_json()

    def run(lines):
        """经发布事件循环恢复并按通用退出路径收尾。"""
        events_loop.run_events(session.settings, session.manifest, lines, confirm=True)

    run(records())
    assert sorted(o.request.order_type for o in session.broker.open_orders()) == [
        "limit",
        "stop",
    ]
    return fixture, run


def test_refresh_records_only_new_fills_before_protection(partial_native, monkeypatch):
    """整户刷新先拿到成交时也要留痕。重启、重放和空轮询都不重复记时。"""
    import time

    fixture, run = partial_native
    broker, clock = fixture.session.broker, fixture.clock
    first = fixture.store.latest_payload("execution_protection")
    assert first and first["source"] == "refresh"
    assert first["execution_times"] == {} and len(first["fills"]) == 1
    assert first["coverage"][0]["owned"] == "2.0"
    assert not first["coverage"][0]["confirmed"]
    received = time.monotonic_ns()
    probes = []

    def timestamps(self, entries):
        """模拟券商原件只提供新增分笔的时刻。"""
        assert self is broker
        probes.extend(x.entry_id for x in entries)
        return {x.entry_id: {"first_received_ns": received} for x in entries}

    monkeypatch.setattr(type(broker), "execution_times", timestamps, raising=False)

    def lines():
        """第二笔补满原票，再经历两次无成交的读取。"""
        for index, volume in enumerate([2, 0, 0]):
            now = clock.now() + timedelta(seconds=1)
            clock.advance(now)
            yield DeploymentEvent(
                event_id=f"continue-{index}",
                quotes=(quote("A", at=now, volume=volume),),
            ).model_dump_json()

    run(lines())
    records = [
        e.payload for e in fixture.store.iter_kind_events({"execution_protection"})
    ]
    assert len(records) == 2 and records[0] == first
    second = records[1]
    assert second["source"] == "refresh"
    assert len(probes) == 1 and probes == second["fills"] != first["fills"]
    assert second["execution_times"][probes[0]]["first_received_ns"] == received
    assert (
        received
        <= second["started_ns"]
        <= second["persisted_ns"]
        <= second["consumed_ns"]
        <= second["checkpoint_started_ns"]
    )
    (stop,) = broker.open_orders()
    assert stop.request.quantity == 4 and stop.request.order_type == "stop"


@pytest.mark.parametrize("race", [False, True])
def test_native_failed_exit_settles_partial_entry(partial_native, monkeypatch, race):
    """输入失败进入正式停机，撤单窗口内的额外成交获得同票保护。"""
    from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio

    fixture, run = partial_native
    session, clock = fixture.session, fixture.clock
    broker = session.broker
    stop_id = next(o.order_id for o in broker.open_orders() if o.request.reduce_only)
    cancel = broker.cancel_order
    close = NativePortfolio.close

    def racing_cancel(ticket):
        """先注入一股成交，再确认撤销最后一股。"""
        if race:
            clock.advance(clock.now() + timedelta(seconds=1))
            broker.process_quote(quote("A", at=clock.now(), volume=1))
        return cancel(ticket)

    def close_with_clock(host):
        """测试仅推进隔离时钟，让竞态成交触发的止损修改到达生效时刻。"""
        close(
            host,
            wait=lambda delay: clock.advance(clock.now() + timedelta(seconds=delay)),
        )

    monkeypatch.setattr(broker, "cancel_order", racing_cancel)
    monkeypatch.setattr(NativePortfolio, "close", close_with_clock)
    with pytest.raises(ValueError, match="Invalid JSON"):
        run(["{"])
    expected = 3 if race else 2
    assert fixture.store.latest_payload("vnpy_shutdown") == {"state": "verified"}
    (stop,) = broker.open_orders()
    assert stop.order_id == stop_id and stop.request.quantity == expected
    clock.advance(clock.now() + timedelta(seconds=1))
    broker.process_quote(quote("A", at=clock.now(), volume=10))
    assert broker.positions()[0].quantity == expected
    assert session.kill_switch.status().state == "halted"


def test_native_unknown_cancel_resumes_only_shutdown(partial_native, monkeypatch):
    """券商已撤但响应丢失，复核原票后恢复只完成停止，普通输入未被消费。"""
    from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio

    fixture, run = partial_native
    session = fixture.session
    broker = session.broker
    (entry,) = [o for o in broker.open_orders() if not o.request.reduce_only]
    calls = []
    cancel = broker.cancel_order

    def lost(ticket):
        """模拟券商已接收撤单后的连接故障。"""
        calls.append(ticket)
        fixture.clock.advance(fixture.clock.now() + timedelta(seconds=1))
        broker.process_quote(quote("A", at=fixture.clock.now(), volume=1))
        cancel(ticket)
        raise ConnectionError("撤单回执丢失")

    monkeypatch.setattr(broker, "cancel_order", lost)
    with pytest.raises(ConnectionError):
        run(["{"])
    assert fixture.store.latest_payload("vnpy_shutdown")["state"] == "pending"
    assert session.kill_switch.status().state == "halted"
    assert session.reconcile_cancellation(entry.order_id).filled_quantity == 3
    close = NativePortfolio.close

    def finish(host):
        """原发布保持暂停且没有普通发送权，仅晚到的一股可以补入保护。"""
        assert not session.armed and session.shutdown_only
        close(
            host,
            wait=lambda delay: fixture.clock.advance(
                fixture.clock.now() + timedelta(seconds=delay)
            ),
        )

    monkeypatch.setattr(NativePortfolio, "close", finish)
    original_halt = session.kill_switch.status()
    assert session.registry.control(session.manifest.deployment_id)["state"] == "paused"
    with pytest.raises(PermissionError, match="上次停机已核对"):
        run([DeploymentEvent(event_id="later").model_dump_json()])
    assert fixture.store.latest_payload("vnpy_shutdown") == {"state": "verified"}
    assert fixture.store.event("input:later") is None and calls == [entry.order_id]
    assert session.kill_switch.status() == original_halt and not session.armed
    assert session.kill_switch.status().state == "halted"
    (stop,) = broker.open_orders()
    assert stop.request.reduce_only and stop.request.quantity == 3


def test_manual_halt_preserves_protection_and_external_orders(partial_native):
    """有限批次已释放进程时，手工停单只撤本发布已登记的普通挂单。"""
    from qrs.brokers.contracts import BrokerOrderRequest

    fixture, _ = partial_native
    session = fixture.session
    session.connect()
    try:
        external = session.broker.submit_order(
            BrokerOrderRequest(
                client_order_id="external",
                symbol="A",
                quantity=1,
                side="buy",
                order_type="limit",
                limit_price=90,
            )
        )
        session.kill_switch.halt("manual")
        (receipt,) = session.cancel_working_orders()
        assert receipt.state == "canceled" and receipt.filled_quantity == 2
        remaining = session.broker.open_orders()
        assert {r.request.client_order_id for r in remaining} == {"stop-1", "external"}
        assert any(r.order_id == external.order_id for r in remaining)
    finally:
        session.disconnect()


def test_paused_native_loop_retires_only_ordinary_orders(partial_native):
    """输入流中收到暂停后，后续输入不投递，券商下次撮合只剩已有两股保护。"""
    fixture, run = partial_native
    session = fixture.session

    def pause():
        """模拟用户在运行器取得发送锁后从控制面暂停。"""
        session.registry.transition(
            session.manifest.deployment_id, "paused", "人工暂停"
        )
        yield DeploymentEvent(event_id="after-pause").model_dump_json()

    run(pause())
    assert fixture.store.event("input:after-pause") is None
    assert fixture.store.latest_payload("vnpy_shutdown") == {"state": "verified"}
    (stop,) = session.broker.open_orders()
    assert stop.request.order_type == "stop" and stop.request.quantity == 2
    at = fixture.clock.now() + timedelta(seconds=1)
    fixture.clock.advance(at)
    session.broker.process_quote(quote("A", at=at, volume=4))
    assert session.broker.positions()[0].quantity == 2
    assert session.kill_switch.status().state == "halted"


def test_unknown_first_cancellation_still_cancels_other_owned_ticket(
    partial_native, monkeypatch
):
    """第一张票的撤单回执丢失后，另一张普通票仍被撤销，减仓止损留场。"""
    fixture, run = partial_native
    broker, clock = fixture.session.broker, fixture.clock
    ordinary = next(
        row.order_id for row in broker.open_orders() if not row.request.reduce_only
    )
    original = ManagedCore.on_bar

    def extra(core, context):
        """在已知时间登记第二张普通票，挂价低于当前市价。"""
        if context.features["kind"] != "second":
            return original(core, context)
        return [
            OrderIntent(
                client_order_id="second",
                symbol="A",
                quantity=1,
                side="buy",
                order_type="limit",
                limit_price=90,
                effective_at=context.decision_at + timedelta(seconds=1),
                expires_at=context.decision_at + timedelta(seconds=30),
            )
        ]

    def inputs():
        """报价不提供流动性，使两张普通票同时留场。"""
        at = clock.now()
        yield DeploymentEvent(
            event_id="second",
            decision=dict(
                available_at=at,
                signal_at=at,
                input_version="v1",
                features={"kind": "second"},
            ),
        ).model_dump_json()
        clock.advance(at + timedelta(seconds=1))
        yield DeploymentEvent(event_id="submit-second").model_dump_json()

    monkeypatch.setattr(ManagedCore, "on_bar", extra)
    run(inputs())
    assert len(broker.open_orders()) == 3
    cancel = broker.cancel_order

    def receipt_lost(ticket):
        """同一组撤单中仅第一张缺失回执。"""
        cancel(ticket)
        if ticket == ordinary:
            raise ConnectionError("单票回执丢失")

    monkeypatch.setattr(broker, "cancel_order", receipt_lost)
    with pytest.raises(ConnectionError):
        run(["{"])
    (stop,) = broker.open_orders()
    assert stop.request.order_type == "stop" and stop.request.quantity == 2
    assert fixture.store.latest_payload("vnpy_shutdown")["state"] == "pending"


def test_cross_day_restart_and_settled_handoff(runtime_factory, monkeypatch, tmp_path):
    """用同一组部分成交和保护输入比较跨日重启与基线，原发送锁及未结持仓分别阻止交接。"""
    import sqlite3
    import time

    from vnpy.trader import engine as trader

    from qrs.deployment.controls.release_handoff import handoff_settled_release
    from qrs.deployment.runtime.vnpy import portfolio
    from qrs.storage.locking import ResourceBusy
    from qrs.strategy.adapters.vnpy.signals import SignalPortfolio

    class Strategy(SignalPortfolio):
        """隔离账户只交易 A。"""

        rule_factory = staticmethod(ManagedCore)
        required_order_types = ("limit", "stop", "market")
        requires_order_modification = True

    def run(name, interrupt):
        """记录每个决策后的资金、持仓、保护票和实际流水。"""
        state = tmp_path / ("native-" + name)
        (state / ".vntrader").mkdir(parents=True)
        monkeypatch.chdir(state)
        monkeypatch.setattr(portfolio, "TRADER_DIR", state)
        monkeypatch.setattr(trader, "TRADER_DIR", state)
        fixture = runtime_factory(ManagedCore(), name=name)
        session = fixture.session
        session.manifest = session.manifest.model_copy(update={"symbols": ("A",)})
        broker = session.broker
        host = portfolio.NativePortfolio(Strategy, session, fixture.store)
        results = []

        def handoff(**kwargs):
            """尝试只切换发布和日志，保留账户与当前停单。"""
            return handoff_settled_release(
                session, from_release="frozen-core", retained_positions={}, **kwargs
            )

        try:
            for i, (seconds, volume, kind) in enumerate(
                [
                    (0, 2, "buy"),
                    (1, 2, None),
                    (1, 0, None),
                    (1, 2, None),
                    (1, 0, None),
                    (11, 0, None),
                    (1, 4, "exit"),
                    (1, 4, None),
                    (1, 4, None),
                    (86400, 0, None),
                ]
            ):
                at = fixture.clock.now() + timedelta(seconds=seconds)
                fixture.clock.advance(at)
                broker.process_quote(quote("A", at=at, volume=volume))
                decision = (
                    dict(
                        signal_at=at,
                        available_at=at,
                        input_version="v1",
                        features={"kind": kind},
                    )
                    if kind
                    else None
                )
                if i == 4 and interrupt:
                    original = broker.account_snapshot

                    def slow(original=original):
                        """只给本地读取注入确定性等待。"""
                        time.sleep(0.05)
                        return original()

                    monkeypatch.setattr(broker, "account_snapshot", slow)
                start = time.monotonic()
                host.process(
                    DeploymentEvent(event_id=at.isoformat(), decision=decision)
                )
                if i == 4 and interrupt:
                    elapsed = time.monotonic() - start
                    monkeypatch.setattr(broker, "account_snapshot", original)
                    print("slow", elapsed)
                    host.release_resources()
                    host = portfolio.NativePortfolio(Strategy, session, fixture.store)
                results.append(
                    (
                        kind,
                        host.strategy.rule.quantity,
                        broker.account_snapshot().cash,
                        [(p.symbol, p.quantity) for p in broker.positions()],
                        [
                            (
                                o.request.order_type,
                                o.request.quantity,
                                o.filled_quantity,
                            )
                            for o in broker.open_orders()
                        ],
                    )
                )
            host.close()
            session.kill_switch.halt("handoff")
            session.registry.transition(name, "paused", "隔离交接")
            session.armed = False
            session.manifest = session.manifest.model_copy(
                update={"release_id": "next"}
            )
            with pytest.raises(ResourceBusy):
                handoff()
            session.disconnect()
            session.connect()
            with pytest.raises(ValueError, match="保留资产"):
                handoff_settled_release(
                    session, from_release="frozen-core", retained_positions={"A": "2"}
                )
            receipt = handoff()
            assert (
                receipt["status"] == "handed_off_halted"
                and session.kill_switch.status().state == "halted"
            )
            with pytest.raises(ValueError, match="原活动发布"):
                handoff()
            with sqlite3.connect(session.database) as db:
                assert db.execute("SELECT release FROM active_sender").fetchone() == (
                    "next",
                )
                entries = db.execute(
                    "SELECT json_extract(body,'$.kind'),"
                    "json_extract(body,'$.quantity'),"
                    "json_extract(body,'$.cash_amount') "
                    "FROM broker_statement_entries ORDER BY rowid"
                ).fetchall()
            print(name, results, entries)
            assert entries and results[-1][1:] == (0, 1000, [], [])
            return results, entries
        finally:
            host.close()
            session.disconnect()

    assert run("reference", False) == run("interrupted", True)


@pytest.mark.parametrize("action", ["replace", "cancel"])
def test_stop_fills_before_dependent_exit(action):
    """撤改时先成交的保护单不能授权原数量卖出。"""
    from datetime import UTC, datetime
    from types import SimpleNamespace as NS
    from unittest.mock import Mock

    from qrs.brokers.contracts import BrokerOrderStatus
    from qrs.brokers.orders.working import WorkingInstructions
    from qrs.data.instruments.clock import SimulationClock

    now = datetime(2026, 12, 22, 15, tzinfo=UTC)
    terms = dict(
        symbol="A",
        side="sell",
        quantity=2,
        reduce_only=True,
        effective_at=now,
        expires_at=now + timedelta(minutes=1),
    )
    prior = OrderIntent(
        **terms,
        order_type="stop",
        stop_price=95,
        client_order_id="adjust",
        action=action,
        target_client_order_id="old",
    )
    follow = OrderIntent(
        **terms,
        order_type="market",
        client_order_id="exit",
        after_client_order_ids=("adjust",),
    )
    work = WorkingInstructions({})
    original = OrderIntent(
        **terms, order_type="stop", stop_price=95, client_order_id="old"
    )
    work.add([original, prior, follow])
    work.done["old"] = "ticket"

    work.done["adjust"] = "ticket"
    work.current["ticket"] = "adjust"
    status = BrokerOrderStatus(
        order_id="ticket",
        request=prior.to_broker_request(now),
        state="filled",
        filled_quantity=2,
    )
    session = NS(
        order_status=Mock(return_value=status),
        submit_order=Mock(),
        clock=SimulationClock(now),
    )
    with pytest.raises(ValueError, match="保护修改后|先决委托"):
        list(work.advance(session, {"ticket": status}, {"A"}))
    session.submit_order.assert_not_called()


def test_dependency_validation_precedes_submission_and_restore():
    """无效批次不应部分写入。恢复不得信任被改动的客户身份及票号。"""
    from datetime import UTC, datetime

    from qrs.brokers.orders.working import WorkingInstructions

    now = datetime(2026, 12, 22, 15, tzinfo=UTC)
    terms = dict(
        symbol="A",
        side="buy",
        order_type="market",
        quantity=2,
        effective_at=now,
        expires_at=now + timedelta(minutes=1),
    )
    first = OrderIntent(**terms, client_order_id="first")
    second = OrderIntent(
        **terms, client_order_id="second", after_client_order_ids=("first",)
    )
    work = WorkingInstructions({})
    with pytest.raises(ValueError, match="成环"):
        work.add(
            [first.model_copy(update=dict(after_client_order_ids=("second",))), second]
        )
    assert not work.intents
    with pytest.raises(ValueError, match="先决"):
        work.add([second])
    assert not work.intents
    work.add([first, second])
    saved = work.snapshot()
    assert WorkingInstructions(saved).snapshot() == saved
    with pytest.raises(ValueError, match="身份"):
        WorkingInstructions(dict(saved, current={"unknown": "first"}))
    saved["intents"]["first"]["client_order_id"] = "different"
    with pytest.raises(ValueError, match="身份"):
        WorkingInstructions(saved)


@pytest.mark.parametrize("path", ["protect", "advance", "finish"])
def test_snapshot_wait_respects_protection_deadline(path):
    """整户查询跨过保护期限时仍须报告过期。不能在查询结束后补发旧意图。"""
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import Mock

    from qrs.brokers.orders.working import WorkingInstructions
    from qrs.data.instruments.clock import SimulationClock

    now = datetime(2026, 12, 22, 15, tzinfo=UTC)
    clock = SimulationClock(now)
    broker = SimpleNamespace(account_snapshot_pending=Mock(return_value=True))
    session = SimpleNamespace(clock=clock, broker=broker, submit_order=Mock())
    stop = OrderIntent(
        symbol="A",
        side="sell",
        quantity=2,
        order_type="stop",
        stop_price=95,
        client_order_id="only-stop",
        time_in_force="gtc",
        reduce_only=True,
        effective_at=now,
        expires_at=now + timedelta(seconds=30),
    )
    work = WorkingInstructions({})
    work.add([stop])
    flags = dict(protection_only=path == "protect", stopping=path == "finish")
    assert list(work.advance(session, {}, {"A"}, **flags)) == []
    broker.account_snapshot_pending.assert_called_once_with()
    assert not work.done and not work.retired
    clock.advance(stop.expires_at)
    for busy in (True, False):
        broker.account_snapshot_pending.return_value = busy
        with pytest.raises(ValueError, match="保护或维护动作过期"):
            list(work.advance(session, {}, {"A"}, **flags))
    session.submit_order.assert_not_called()


def _during_snapshot(host, broker, clock, patch, stopping):
    """用盈透原始查询屏障和原生组合模拟成交抢在账户回执前到达。"""
    from queue import Queue
    from types import SimpleNamespace
    from unittest.mock import Mock

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession
    from qrs.deployment.runtime.events_loop import continuous_events
    from qrs.deployment.runtime.input_resources import MarketInbox

    cfg = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=1, client_id=2, account="DUFIXTURE"
    )
    api = BrokerSession(cfg, Queue())
    api.client = Mock()
    api.account_subscription_lease = Mock()
    adapter = IBKRBrokerAdapter(cfg, session=api)
    original = broker.account_snapshot
    inbox = MarketInbox(10, clock=clock)
    request = api.begin_snapshot()

    def snapshot():
        """真实风控读账户会再次进入同一连接的快照入口。"""
        if api.account_refreshing:
            api.begin_snapshot()
        return original()

    def busy():
        """使用真实连接的占用判断。"""
        return adapter.account_snapshot_pending()

    patch.setattr(broker, "account_snapshot", snapshot)
    patch.setattr(broker, "account_snapshot_pending", busy, raising=False)
    rounds = []

    def collect():
        """先收到成交并跨过保护生效时间，再完成原查询。"""
        rounds.append(clock.now())
        if len(rounds) == 1:
            inbox.wake(account=True, reason="fill")
            return False
        if len(rounds) == 2:
            clock.advance(clock.now() + timedelta(microseconds=2))
            return False
        assert host.strategy.rule.quantity == 2
        assert not any(o.request.order_type == "stop" for o in broker.open_orders())
        api.values.update(
            {
                "AccountReady:": "true",
                "NetLiquidation:USD": "100",
                "AvailableFunds:USD": "50",
            }
        )
        api.ready.update(request.required)
        assert api.poll_snapshot(request) is not None
        return True

    if stopping:
        while not collect():
            host.drain_protection()
            host.drain_protection()
    else:
        inputs = SimpleNamespace(inbox=inbox, receive_pending=lambda now: None)
        stream = continuous_events(
            inputs, host.session, observations=[collect], protect=host.drain_protection
        )
        assert next(stream).event_id.startswith("account-")
    assert not api.account_refreshing and len(rounds) == 3
    host.drain_protection()
    stops = [o for o in broker.open_orders() if o.request.order_type == "stop"]
    assert [o.request.quantity for o in stops] == [2]


@pytest.mark.parametrize(
    "interrupt,overlap",
    [(False, None), (True, None), (False, "running"), (False, "stopping")],
)
def test_protection_without_blocked_history(
    runtime_factory, monkeypatch, tmp_path, interrupt, overlap
):
    """在完整历史不可用时先反馈原票成交。重复投递和重启不能重复保护。"""
    import time
    from hashlib import sha256

    from vnpy.trader import engine as trader

    from qrs.deployment.runtime.vnpy import portfolio
    from qrs.strategy.adapters.vnpy.signals import SignalPortfolio

    class Protected(SignalPortfolio):
        """复用合成策略和真实的持久动作队列。"""

        rule_factory = staticmethod(ManagedCore)
        required_order_types = ("limit", "stop", "market")
        requires_order_modification = True

    state = tmp_path / "native"
    (state / ".vntrader").mkdir(parents=True)
    monkeypatch.chdir(state)
    monkeypatch.setattr(portfolio, "TRADER_DIR", state)
    monkeypatch.setattr(trader, "TRADER_DIR", state)
    # 同机并行比较两个冻结版本时，测试临时目录的末级名称相同。
    suffix = sha256(str(tmp_path).encode()).hexdigest()[:12]
    fixture = runtime_factory(ManagedCore(), name=f"paper-{suffix}")
    session, clock = fixture.session, fixture.clock
    session.manifest = session.manifest.model_copy(update={"symbols": ("A",)})
    broker = session.broker
    host = portfolio.NativePortfolio(Protected, session, fixture.store)
    try:
        begin = clock.now()
        broker.process_quote(quote("A", at=begin, volume=2))
        host.process(
            DeploymentEvent(
                event_id="entry",
                decision=dict(
                    signal_at=begin,
                    available_at=begin,
                    input_version="v1",
                    features={"kind": "buy"},
                ),
            )
        )
        clock.advance(begin + timedelta(seconds=1))
        broker.process_quote(quote("A", at=clock.now(), volume=2))
        host.process(DeploymentEvent(event_id="submit"))
        entries = broker.fetch_statement_entries(
            begin, clock.now() + timedelta(microseconds=1)
        )
        assert broker.positions()[0].quantity == 2
        session.record_statements(entries)

        def verified(self, tickets, seen):
            """确认原票并只消费新成交。"""
            assert self is broker
            return [
                e
                for e in entries
                if e.kind == "fill" and e.order_id in tickets and e.entry_id not in seen
            ]

        def unavailable(*args):
            """保护先行阶段不应请求完整历史。"""
            pytest.fail("unrelated history read")

        with monkeypatch.context() as patch:
            patch.setattr(type(broker), "confirmed_executions", verified, raising=False)
            patch.setattr(broker, "fetch_statement_entries", unavailable)
            start = time.monotonic_ns()
            if overlap:
                _during_snapshot(host, broker, clock, patch, overlap == "stopping")
            else:
                host.drain_protection()
            assert host.strategy.rule.quantity == 2
            clock.advance(clock.now() + timedelta(microseconds=2))
            if interrupt:
                original = host.gateway.record_submission

                def crash(request):
                    """写完意图后模拟中断。"""
                    original(request)
                    raise InterruptedError

                patch.setattr(host.gateway, "record_submission", crash)
                with pytest.raises(InterruptedError):
                    host.advance(protection_only=True)
                patch.setattr(host.gateway, "record_submission", original)
                assert not any(
                    v.request.order_type == "stop" for v in broker.open_orders()
                )
            host.advance(protection_only=True)
            host.drain_protection()
            elapsed = time.monotonic_ns() - start
            (stop,) = [
                v for v in broker.open_orders() if v.request.order_type == "stop"
            ]
            assert stop.request.quantity == 2 and host.strategy.rule.quantity == 2
            print("protection_ns", elapsed, interrupt)
        host.refresh()
        assert host.protection_coverage()[0]["confirmed"]
        host.release_resources()
        host = portfolio.NativePortfolio(Protected, session, fixture.store)
        assert host.strategy.rule.quantity == 2 and len(host.seen) == 1
        assert [
            v.order_id for v in broker.open_orders() if v.request.order_type == "stop"
        ] == [stop.order_id]
    finally:
        host.close()
        session.disconnect()
