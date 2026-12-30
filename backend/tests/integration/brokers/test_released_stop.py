"""隔离模拟已让出保护的退出与恢复，核对真实账户提交阶段和原票复查。"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from support.replay_fixtures import AT

from qrs.brokers.contracts import BrokerOrderStatus, QuoteUnavailable
from qrs.brokers.orders.intent import OrderIntent
from qrs.brokers.orders.session import AccountOrderSession
from qrs.brokers.orders.working import WorkingInstructions
from qrs.brokers.risk.stop import KillSwitchStore, cross_boundary


def order(key, size, *, after=None, target=None):
    """提前固定原票、缩量、卖出及恢复的依赖关系。"""
    return OrderIntent(
        client_order_id=key,
        symbol="DEMO",
        side="sell",
        order_type="market" if after else "stop",
        quantity=size,
        stop_price=None if after else "12.22",
        reduce_only=True,
        time_in_force="day" if after else "gtc",
        action="replace" if target else "submit",
        target_client_order_id=target,
        after_client_order_ids=(after,) if after else (),
        effective_at=AT,
        expires_at=AT + timedelta(seconds=30),
    )


class Market:
    """保留独立的提交、回读和原票条款，在指定位置模拟故障。"""

    adapter_id = "ibkr"
    config = SimpleNamespace(environment="paper")

    def __init__(self):
        """准备已提交的原票和同票缩量。"""
        self.writes = []
        self.reads = []
        self.holding = 183
        self.competitor = False
        self.mode = "fresh"
        self.current = None

    def account_snapshot(self):
        """日内权益不变。"""
        return SimpleNamespace(
            observed_at=AT, equity=Decimal(120000), account_id="paper"
        )

    def protection_snapshot(self, request):
        """按单一净仓及已确认的活动票计算最大可卖量。"""
        prior = self.current
        positions = [SimpleNamespace(symbol="DEMO", quantity=self.holding)]
        orders = [prior] if prior else []
        if self.competitor:
            orders.append(prior.model_copy(update={"order_id": "11:9"}))
        original = (
            dict(order_id=7, perm_id=777, quantity=int(prior.request.quantity))
            if prior
            else None
        )
        return (self.account_snapshot(), positions, orders), lambda: None, original

    def validate(self, request, **kwargs):
        """仅在缩量生效后的普通退出上注入失效。"""
        if request.order_type == "market":
            if self.mode == "quote":
                raise QuoteUnavailable(request.symbol, "missing")
            if self.mode == "foreign":
                raise QuoteUnavailable("OTHER", "missing")
            if self.mode in {"stale_quote", "unknown_position"}:
                raise ValueError(self.mode)
        return {"price_observed_at": AT.isoformat()}

    def submit_checked(self, request, ready, **kwargs):
        """保留原生写出检查，模拟券商接收和丢回执。"""
        assert ready()
        cross_boundary()
        self.writes.append(request.client_order_id)
        if request.order_type == "market":
            if self.mode == "lost":
                raise TimeoutError("lost")
            return BrokerOrderStatus(order_id="11:8", request=request, state="rejected")
        self.current = BrokerOrderStatus(
            order_id="11:7", request=request, state="open", broker_status="PreSubmitted"
        )
        return self.current.model_copy(update=dict(broker_status="submitted"))

    def lookup_submission(self, request, start, end, *, original):
        """查询必须晚于发送，且原件只能是已受理的缩量。"""
        assert self.writes[-1] == request.client_order_id
        assert original == dict(order_id=7, perm_id=777, quantity=83)
        self.reads.append(request.client_order_id)
        return None if self.mode == "unclear" else self.current

    def order_status(self, ticket, request):
        """普通缓存可能保留旧版本，不能据此确认恢复。"""
        assert ticket == self.current.order_id and request == self.current.request
        return self.current


@pytest.fixture
def reduced(tmp_path):
    """经账户发送初始保护和缩量，检查点重载后再发下游动作。"""
    broker = Market()
    clock = SimpleNamespace(now=lambda: AT)
    session = AccountOrderSession(
        broker,
        clock=clock,
        limits=SimpleNamespace(
            max_daily_loss_fraction=0.1,
            max_drawdown_fraction=0.1,
            max_quote_age_seconds=10,
            max_consecutive_rejects=3,
            max_daily_buy_equity_fraction=None,
            checks_payment=False,
        ),
        kill_switch=KillSwitchStore(tmp_path / "ledger.db", clock=clock),
        timezone=AT.tzinfo,
        authorize=lambda request, now: None,
    )
    session.armed = True
    session.check_order = broker.validate
    session.manifest = SimpleNamespace(
        execution_policy=SimpleNamespace(protection_recheck_seconds=45)
    )
    session.order_status = broker.order_status
    work = WorkingInstructions({})
    work.add(
        [
            order("initial", 183),
            order("shrink", 83, target="initial"),
            order("sale", 100, after="shrink"),
        ]
    )
    tickets = {}
    steps = work.advance(session, tickets, {"DEMO"}, consumed={})
    assert next(steps).request.quantity == 183
    assert next(steps).request.quantity == 83
    steps.close()
    return session, WorkingInstructions(work.snapshot()), tickets


@pytest.mark.parametrize("fault", ["stale_quote", "quote", "reject"])
def test_restore_after_no_sale(reduced, fault):
    """已证明退出未发或被拒。重回原数量只接受新回读，禁止把历史缓存当新受理。"""
    session, work, tickets = reduced
    broker = session.broker
    broker.mode = fault
    (sale,) = work.advance(session, tickets, {"DEMO"}, consumed={})
    if fault == "reject":
        assert sale.state == "rejected" and broker.writes[-1] == "sale"
    else:
        assert sale.state == "canceled" and sale.broker_status == "not_submitted"
        assert session.submission_phase("sale") == "retired_before_send"
        assert broker.writes == ["initial", "shrink"]
    assert session.recorded_submission("sale") == sale
    work.add([order("restore", 183, target="shrink")])
    (result,) = work.advance(session, tickets, {"DEMO"}, consumed={})
    assert result.order_id == "11:7" and result.request.quantity == 183
    assert session.recorded_submission("restore") == result
    assert broker.reads == ["restore"]
    assert session.armed and session.kill_switch.status().state == "armed"


@pytest.mark.parametrize("fault", ["lost", "foreign", "unknown_position", "disabled"])
def test_do_not_assume_sale_unwritten(reduced, fault):
    """不相关的报价故障或无授权时继续拦截，写后失联不恢复。"""
    session, work, tickets = reduced
    session.broker.mode = fault
    if fault == "disabled":
        session.broker.mode = "stale_quote"
        session.manifest.execution_policy.protection_recheck_seconds = 0
    with pytest.raises((TimeoutError, ValueError, QuoteUnavailable)):
        list(work.advance(session, tickets, {"DEMO"}, consumed={}))
    if fault == "lost":
        assert session.submission_phase("sale") == "unknown"
        assert session.kill_switch.status().state == "halted"
    else:
        assert session.submission_phase("sale") == "not_submitted"
    assert session.broker.reads == [] and "sale" not in work.done


@pytest.mark.parametrize("fault", ["unclear", "less", "competing", "disabled"])
def test_restoration_needs_unique_evidence(reduced, fault):
    """保护不足、存在竞争卖单和事后证据不全必须分别阻断并留下正确发送阶段。"""
    session, work, tickets = reduced
    broker = session.broker
    broker.mode = fault
    (sale,) = work.advance(session, tickets, {"DEMO"}, consumed={})
    assert sale.state == "rejected"
    if fault == "less":
        broker.holding -= 1
    if fault == "competing":
        broker.competitor = True
    if fault == "disabled":
        session.manifest.execution_policy.protection_recheck_seconds = 0
    work.add([order("restore", 183, target="shrink")])
    with pytest.raises(PermissionError):
        list(work.advance(session, tickets, {"DEMO"}, consumed={}))
    assert "restore" not in work.done
    if fault == "unclear":
        assert session.submission_phase("restore") == "unknown"
        assert broker.reads == ["restore"]
        assert session.kill_switch.status().state == "halted"
    else:
        assert session.submission_phase("restore") == "not_submitted"
        assert broker.reads == []
