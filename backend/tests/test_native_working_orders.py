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
        host.close()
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
