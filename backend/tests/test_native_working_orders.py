"""用原生组合引擎与真实模拟账本核对部分成交、同票修改、重启和能力拒绝。"""

from datetime import timedelta

import pytest
from _stage3_fixtures import quote
from _stage3_fixtures import runtime_factory as runtime_factory

from qrs.brokers.orders.intent import OrderIntent
from qrs.deployment.runtime.events_loop import DeploymentEvent


class ManagedCore:
    """四股入场，部分成交后保护，显式撤保护再平仓。"""

    def quote_symbols(self, features):
        """此样本只消费一只股票的报价。"""
        return ("A",)

    def on_order(self, fact, *, at):
        """计数可检验重启是否重复投递旧终态。"""
        self.order_reports += 1
        return ()

    def __init__(self):
        """初始化确定性策略状态。"""
        self.quantity = 0
        self.stop = None
        self.count = 0
        self.order_reports = 0

    def dump_state(self):
        """保存全部可恢复字段。"""
        return vars(self).copy()

    def load_state(self, state):
        """恢复字段。"""
        if state:
            vars(self).update(state)

    def on_bar(self, context):
        """入场与退出均由外部可知事件决定。"""
        at = context.decision_at
        base = dict(
            symbol="A",
            quantity=4,
            effective_at=at + timedelta(seconds=1),
            expires_at=at + timedelta(seconds=40),
        )
        if context.features["kind"] == "buy":
            return [
                OrderIntent(
                    **base,
                    client_order_id="buy",
                    side="buy",
                    order_type="limit",
                    limit_price=100,
                )
            ]
        if context.features["kind"] == "exit":
            return [
                OrderIntent(
                    **base,
                    client_order_id="cancel",
                    side="sell",
                    order_type="stop",
                    stop_price=95,
                    reduce_only=True,
                    action="cancel",
                    target_client_order_id=self.stop,
                ),
                OrderIntent(
                    **base,
                    client_order_id="exit",
                    side="sell",
                    order_type="market",
                    reduce_only=True,
                    after_client_order_ids=("cancel",),
                ),
            ]
        return []

    def on_fill(self, entry, *, at):
        """每笔买入追加保护，改单总量包含原票已成交部分。"""
        self.quantity += int(entry.quantity)
        if entry.quantity < 0:
            return []
        self.count += 1
        previous, self.stop = self.stop, "stop-" + str(self.count)
        return [
            OrderIntent(
                client_order_id=self.stop,
                symbol="A",
                side="sell",
                quantity=self.quantity,
                order_type="stop",
                stop_price=95,
                reduce_only=True,
                time_in_force="gtc",
                effective_at=at + timedelta(microseconds=1),
                expires_at=at + timedelta(seconds=100 if previous else 10),
                action="replace" if previous else "submit",
                target_client_order_id=previous,
            )
        ]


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
        reports = host.strategy.rule.order_reports
        host.release_resources()
        host = portfolio.NativePortfolio(ProtectedStrategy, session, fixture.store)
        assert (
            host.strategy.rule.order_reports == reports
            and host.strategy.rule.quantity == 4
        )
        advance(11, 0)
        assert [o.order_id for o in broker.open_orders()] == [stop.order_id]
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
    fixture, run = partial_native
    session = fixture.session
    broker = session.broker
    (entry,) = [o for o in broker.open_orders() if not o.request.reduce_only]
    calls = []
    cancel = broker.cancel_order

    def lost(ticket):
        """模拟券商已接收撤单后的连接故障。"""
        calls.append(ticket)
        cancel(ticket)
        raise ConnectionError("撤单回执丢失")

    monkeypatch.setattr(broker, "cancel_order", lost)
    with pytest.raises(ConnectionError):
        run(["{"])
    assert fixture.store.latest_payload("vnpy_shutdown")["state"] == "pending"
    assert session.kill_switch.status().state == "halted"
    assert session.reconcile_cancellation(entry.order_id).filled_quantity == 2
    session.kill_switch.resume(confirm=True, operator="test")
    session.registry.transition(session.manifest.deployment_id, "active", "隔离恢复")
    with pytest.raises(PermissionError, match="上次停机已核对"):
        run([DeploymentEvent(event_id="later").model_dump_json()])
    assert fixture.store.latest_payload("vnpy_shutdown") == {"state": "verified"}
    assert fixture.store.event("input:later") is None and calls == [entry.order_id]
    assert session.kill_switch.status().state == "halted"
    (stop,) = broker.open_orders()
    assert stop.request.reduce_only and stop.request.quantity == 2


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
