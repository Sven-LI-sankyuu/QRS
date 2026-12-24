"""匿名时钟、关键行情及部署唤醒回归，无账户及外部连接。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from qrs.brokers.contracts import BrokerQuote, EntryCondition
from qrs.deployment.observation.market_health import market_status
from qrs.deployment.runtime.events_loop import continuous_events
from qrs.deployment.runtime.input_resources import MarketInbox


def test_account_wake_before_market_and_no_extra_poll():
    """连续事件每次读取最新状态，账户优先，已完成输入不附加轮询。"""
    now = datetime(2026, 1, 1, tzinfo=UTC)
    inbox = MarketInbox(2)
    token, _, _ = inbox.snapshot()
    inbox.wake(account=True)
    inbox.wait(token, 10)
    session = SimpleNamespace(
        manifest=SimpleNamespace(
            observation=SimpleNamespace(poll_seconds=5),
            execution_policy=SimpleNamespace(
                authorization_expires_at=now + timedelta(seconds=30)
            ),
            deployment_id="sample",
        ),
        clock=SimpleNamespace(now=lambda: now),
        registry=SimpleNamespace(permits_submission=lambda *_: True),
        kill_switch=SimpleNamespace(status=lambda: SimpleNamespace(state="armed")),
    )
    names = iter(["minute", "quote"])
    core = SimpleNamespace(
        inbox=inbox, poll_inputs=lambda now: [dict(event_id=next(names))]
    )
    events = continuous_events(core, session)
    assert next(events).event_id.startswith("account-")
    assert next(events).event_id == "minute"
    assert next(events).event_id == "quote"


def test_market_health_cannot_inherit_an_old_quote():
    """多请求同因拒绝只产生一个问题，过时或休市不可冒充取价成功。"""
    now = datetime(2026, 1, 1, tzinfo=UTC)
    data = dict(
        session_open=now.isoformat(),
        session_close=(now + timedelta(hours=1)).isoformat(),
        at=now.isoformat(),
        connection="A",
        minute=None,
        history={},
        overload=False,
        continuous=[],
        required=["A", "B"],
        valid=[],
        unserved=[],
        requests=[
            dict(
                instrument_id=k,
                kind="quote",
                health=dict(state="unavailable", reason="ibkr_10197"),
            )
            for k in ("A", "B")
        ],
        allocated=[],
        sent=[],
        observed=0,
        attempted=2,
        conditions=[],
        displaced=[],
    )
    status = market_status(data, now)
    assert not status["ok"] and len(status["issues"]) == 1
    assert status["issues"][0]["errors"] == ["ibkr_10197"]
    data["valid"] = ["A", "B"]
    for req in data["requests"]:
        req["health"] = dict(state="live", last_valid_at=now.isoformat())
    assert market_status(data, now)["ok"]
    assert not market_status(data, now + timedelta(seconds=11))["ok"]
    assert not market_status(data, now + timedelta(hours=1))["active"]


def test_final_condition_rechecks_ask_and_deadline():
    """过期、触价回落或单边早于窗口时不得沿用先前的判断。"""
    t = datetime(2026, 1, 1, tzinfo=UTC)
    row = EntryCondition(
        identity="a",
        symbol="X",
        eligible_at=t,
        expires_at=t + timedelta(seconds=5),
        minimum_ask=10,
    )
    q = BrokerQuote(symbol="X", bid=9, ask=10, observed_at=t)
    broker = SimpleNamespace(latest_quote=lambda symbol: q)
    assert row.satisfied(broker, t)
    assert not row.satisfied(broker, row.expires_at)
    q = q.model_copy(update=dict(ask=9))
    assert not row.satisfied(broker, t)
    q = q.model_copy(update=dict(ask=10, observed_at=t - timedelta(seconds=1)))
    assert not row.satisfied(broker, t)


def test_slow_submission_cannot_outlive_shorter_instruction():
    """即使条件仍存在，进入发送端的截止也不得超过本次动作上限。"""
    from qrs.brokers.orders.intent import OrderIntent

    now = datetime(2026, 1, 1, tzinfo=UTC)
    condition = EntryCondition(
        identity="a",
        symbol="X",
        eligible_at=now,
        expires_at=now + timedelta(minutes=1),
        minimum_ask=10,
    )
    action = OrderIntent(
        condition=condition,
        client_order_id="release",
        symbol="Y",
        side="sell",
        quantity=1,
        order_type="limit",
        limit_price=10,
        reduce_only=True,
        effective_at=now,
        expires_at=now + timedelta(seconds=3),
    )
    request = action.to_broker_request(now)
    assert request.condition.expires_at == action.expires_at
    assert condition.expires_at > request.condition.expires_at
    assert not request.condition.satisfied(None, action.expires_at)


def test_market_recovery_checks_requested_symbols_and_actual_receipts():
    """相同数量的错误标的、抢先旧报价、重复请求和空分钟均不能补齐原标的。"""
    now = datetime(2026, 1, 1, 15, tzinfo=UTC)
    request = dict(
        kind="quote",
        instrument_id="A",
        sent_at=now.isoformat(),
        health=dict(
            state="live", last_valid_at=(now - timedelta(seconds=1)).isoformat()
        ),
    )
    row = dict(
        session_open=(now - timedelta(hours=1)).isoformat(),
        session_close=(now + timedelta(hours=1)).isoformat(),
        connection="new",
        at=now.isoformat(),
        required=["A"],
        valid=["A"],
        unserved=[],
        requests=[request],
        minute=dict(
            ended_at=now.isoformat(), expected=["B"], received=["B"], missing=[]
        ),
        continuous=["A"],
        history={},
        overload=False,
        allocated=[],
        sent=[],
        observed=0,
        attempted=0,
        conditions=[],
        displaced=[],
    )
    result = market_status(row, now)
    assert not result["valid"] and not result["ok"]
    assert {i["code"] for i in result["issues"]} == {"market_minutes", "market_quotes"}
    request["health"]["last_valid_at"] = now.isoformat()
    row["requests"] = [request, request]
    assert not market_status(row, now)["valid"]
    row["requests"] = [request]
    row["minute"]["expected"] = ["A"]
    assert not market_status(row, now)["covered"]
    row["minute"]["received"] = ["A"]
    assert market_status(row, now)["ok"]
    row["minute"]["ended_at"] = (now + timedelta(seconds=1)).isoformat()
    assert not market_status(row, now)["ok"]


def test_market_check_projection_does_not_duplicate_live_alarm_or_reopen_history():
    """概览与部署使用同一待核记录，切换连接后重新取证，休市不沿用历史告警。"""
    from qrs.deployment.observation.market_health import pending_market_checks

    market = dict(
        active=True,
        ok=True,
        connection="new",
        release="r2",
        session_open="s2",
        issues=[],
    )
    incident = dict(
        connection="old", release="r1", session_open="s1", state="recovering"
    )
    families = {"market:market_quotes:L2": incident}
    assert not pending_market_checks(families, dict(market, active=False))
    (check,) = pending_market_checks(families, market)
    assert check["recovery_phase"] == "unverified"
    assert not pending_market_checks(
        families, dict(market, ok=False, issues=[dict(code="market_quotes")])
    )
    incident.update(connection="new", release="r2", session_open="s2")
    (check,) = pending_market_checks(families, market)
    assert check["recovery_phase"] == "recovering"
    incident["state"] = "healthy"
    assert not pending_market_checks(families, market)
