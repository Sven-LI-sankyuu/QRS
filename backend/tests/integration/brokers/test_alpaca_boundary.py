"""以真实受管订单会话和隔离的模拟响应，复核停单下单股结清与发送前报价时限。"""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
import requests

from qrs.brokers.adapters.alpaca import adapter
from qrs.brokers.contracts import BrokerOrderRequest
from qrs.brokers.orders.session import AccountOrderSession
from qrs.brokers.risk.limits import AccountRiskLimits
from qrs.brokers.risk.stop import KillSwitchStore
from qrs.config import Settings
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession


@pytest.fixture
def simulated(tmp_path, monkeypatch):
    """账户、订单原票和控制审计使用隔离库，所有供应商请求留在单进程内。"""
    start = datetime(2026, 1, 6, 4, tzinfo=UTC)
    end = start + timedelta(hours=2)
    scope = dict(
        start=start,
        end=end,
        max_quantity=1,
        max_fraction=0.1,
        max_age=10,
        feed="overnight",
        symbols=["AAA"],
    )
    clock = NS(at=start + timedelta(minutes=5))
    clock.now = lambda: clock.at

    class Instant(datetime):
        """在报价与提交之间推进时间，不依赖实际等待。"""

        @classmethod
        def now(cls, tz):
            """真实适配器看到的当前时刻。"""
            return clock.at.astimezone(tz)

    monkeypatch.setattr(adapter, "datetime", Instant)
    broker = adapter.AlpacaBroker(
        Settings(tmp_path, tmp_path / "storage"), "example", "example", overnight=scope
    )
    observed = NS(positions=0, quotes=0, accounts=0, writes=[], orders=0)
    veto = NS(where="", at=0)
    switch = KillSwitchStore(tmp_path / "account.sqlite3", clock=clock)
    switch.halt("strategy_runtime_failed:ValueError")
    current = dict(state="paused", revision=3)

    def offline(method, url, **kwargs):
        """只返回合成券商原文，在指定只读回调中打入并发变更。"""
        assert method in ("GET", "POST")
        part = url.split("/v2/")[1]
        data = None
        if method == "POST":
            assert part == "orders"
            body = kwargs["json"]
            observed.writes.append((clock.at, body))
            data = dict(
                body,
                id="only",
                filled_qty="0",
                filled_avg_price=None,
                status="accepted",
            )
        elif part == "account":
            observed.accounts += 1
            data = dict(
                id="other"
                if veto.where == "foreign" and observed.accounts >= veto.at
                else "example",
                status="ACTIVE",
                currency="USD",
                cash="9900",
                equity="10000",
                buying_power="10000",
                trading_blocked=False,
                account_blocked=False,
                trade_suspended_by_user=False,
            )
        elif part == "positions":
            observed.positions += 1
            if observed.positions == veto.at:
                if veto.where == "new_halt":
                    switch.halt("later", explicit=True, operator="reviewer")
                if veto.where == "paused_again":
                    current.update(revision=4)
                if veto.where == "delay":
                    clock.at += timedelta(seconds=11)
            quantity = (
                "2" if veto.where == "excess" and observed.positions >= veto.at else "1"
            )
            data = [
                dict(
                    asset_id="aaa",
                    symbol="AAA",
                    qty=quantity,
                    avg_entry_price="100",
                    unrealized_pl="0",
                )
            ]
        elif part == "orders":
            observed.orders += 1
            data = []
        elif part == "stocks/quotes/latest":
            observed.quotes += 1
            assert kwargs["params"] == dict(symbols="AAA", feed="overnight")
            data = dict(quotes=dict(AAA=dict(t=clock.at.isoformat(), bp=99, ap=100)))
        elif part == "assets/AAA":
            data = {
                "class": "us_equity",
                "symbol": "AAA",
                "tradable": True,
                "status": "active",
                "attributes": ["overnight_tradable"],
            }
        elif part == "account/configurations":
            data = dict(disable_overnight_trading=False)
        elif part == "calendar":
            data = [dict(date="2026-01-06")]
        assert data is not None, part
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(data).encode()
        return result

    monkeypatch.setattr(broker.session, "request", offline)
    broker.connect()
    observed.accounts = 0
    session = BrokerDeploymentSession.__new__(BrokerDeploymentSession)
    session._writer = object()
    session.manifest = NS(
        environment="paper",
        deployment_id="example",
        symbols=["AAA"],
        broker=NS(kind="alpaca"),
        account_digest=hashlib.sha256(b"example").hexdigest()[:20],
        execution_policy=NS(
            authorization_expires_at=end,
            allow_order_submission=True,
            cycle_sessions=None,
            session_scoped=False,
        ),
    )
    session.registry = NS(
        control=lambda dep: dict(current), permits_submission=lambda dep, now: False
    )
    AccountOrderSession.__init__(
        session,
        broker,
        clock=clock,
        limits=AccountRiskLimits(max_order_notional=1000, max_quote_age_seconds=10),
        kill_switch=switch,
        timezone=UTC,
        authorize=session._authorize_order,
    )
    session.shutdown_only = True
    request = BrokerOrderRequest(
        client_order_id="close-test",
        symbol="AAA",
        quantity=1,
        side="sell",
        order_type="limit",
        reduce_only=True,
        limit_price=99,
        submit_before=clock.at + timedelta(seconds=32),
    )
    yield session, request, veto, observed
    broker.disconnect()


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "no_confirmation",
        "no_writer",
        "active",
        "wrong_symbol",
        "buy",
        "too_late",
        "manual_order",
        "live",
        "market",
        "longer",
        "unknown",
        "wrong_broker",
        "unbounded",
    ],
)
def test_shutdown_exit(simulated, case):
    """只有明确授权的限时单股卖出允许写一次，其余条件必须在请求前拒绝。"""
    s, req, veto, facts = simulated
    if case == "no_writer":
        s._writer = None
    if case == "active":
        s.armed = True
    if case == "live":
        s.manifest.environment = "live"
    if case == "manual_order":
        req = req.model_copy(update={"reduce_only": False})
    if case == "wrong_symbol":
        req = req.model_copy(update={"symbol": "BBB"})
    if case == "buy":
        req = req.model_copy(update={"side": "buy"})
    if case == "wrong_broker":
        s.manifest.broker.kind = "ibkr"
    if case == "market":
        req = req.model_copy(update={"order_type": "market", "limit_price": None})
    if case == "too_late":
        s.clock.at = req.submit_before
    if case == "longer":
        req = req.model_copy(
            update={"submit_before": s.clock.at + timedelta(seconds=61)}
        )
    if case == "unbounded":
        req = req.model_copy(update={"submit_before": None})
    if case == "unknown":
        with sqlite3.connect(s.database) as db:
            db.execute("insert into broker_cancellations values('prior','now',NULL)")
    if case == "normal":
        for _ in range(2):
            status = s.submit_confirmed_exit(req, operator="test", confirm=True)
            assert status.broker_status == "accepted" and status.request == req
        assert len(facts.writes) == 1
        assert facts.writes[0][1] == dict(
            client_order_id="close-test",
            symbol="AAA",
            qty="1",
            side="sell",
            type="limit",
            extended_hours=True,
            limit_price="99",
            time_in_force="day",
        )
    else:
        with pytest.raises(PermissionError):
            s.submit_confirmed_exit(
                req, operator="test", confirm=case != "no_confirmation"
            )
        assert not facts.writes
    assert (
        s._confirmed_exit is None
        and s.kill_switch.status().state == "halted"
        and s.armed == (case == "active")
    )


@pytest.mark.parametrize(
    "where,at",
    [
        ("new_halt", 1),
        ("paused_again", 1),
        ("new_halt", 3),
        ("foreign", 1),
        ("foreign", 2),
        ("delay", 4),
        ("excess", 4),
    ],
)
def test_interleaving(simulated, where, at):
    """核量后有新停单、变更账号、过时行情或多余持仓时，已确认退出也不能继续发。"""
    s, req, veto, facts = simulated
    veto.where, veto.at = where, at
    try:
        result = s.submit_confirmed_exit(req, operator="test", confirm=True)
    except (ValueError, PermissionError) as exc:
        print("blocked", where, at, str(exc))
        assert not facts.writes
    else:
        print(
            "returned",
            where,
            at,
            result.broker_status,
            "writes",
            len(facts.writes),
            facts.positions,
            facts.accounts,
        )
        assert result.broker_status == "not_submitted" and not facts.writes
    assert (
        s._confirmed_exit is None
        and not s.armed
        and s.kill_switch.status().state == "halted"
    )


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "age",
        "deadline",
        "halt",
        "revision",
        "timeout",
        "response",
        "duplicate",
    ],
)
def test_last_write(simulated, monkeypatch, case):
    """只模拟最底层网络，真实传输限流等到名额后再次核时。越界不发，写出后失败不重试。"""
    s, req, veto, facts = simulated
    provider = s.broker.session
    original = type(provider).request.__get__(provider)
    fake = provider.request
    wire = []

    def dispatch(method, url, **kwargs):
        """GET 继续交给受控账户，提交实际经过生产限流和回调。"""
        if method == "POST":
            return original(method, url, **kwargs)
        return fake(method, url, **kwargs)

    def token():
        """故障发生在等限流名额期间。"""
        if case == "age":
            s.clock.at += timedelta(seconds=10, microseconds=1)
        if case == "deadline":
            s.clock.at = req.submit_before
        if case == "halt":
            s.kill_switch.halt("new_stop", operator="test", explicit=True)
        if case == "revision":
            s.registry.control = lambda dep: dict(state="paused", revision=4)

    def send(self, request, **kwargs):
        """记录已交给网络的订单，并能模拟送达后回执丢失。"""
        assert request.method == "POST"
        wire.append(request.body)
        if case == "timeout":
            raise requests.Timeout()
        if case == "response":
            failed = requests.Response()
            failed.status_code = 503
            return failed
        return fake(request.method, request.url, json=json.loads(request.body))

    monkeypatch.setattr(provider, "request", dispatch)
    monkeypatch.setattr(provider, "_take_token", token)
    monkeypatch.setattr(requests.Session, "send", send)

    def submit():
        """同一人工确认操作，使用相同客户单号。"""
        return s.submit_confirmed_exit(req, operator="verified", confirm=True)

    if case in ("timeout", "response"):
        with pytest.raises(requests.RequestException):
            submit()
        with pytest.raises(PermissionError, match="unknown"):
            submit()
        assert len(wire) == 1 and s.submission_phase(req.client_order_id) == "unknown"
    elif case in ("normal", "duplicate"):
        assert submit().broker_status == "accepted"
        if case == "duplicate":
            assert submit().broker_status == "accepted"
        assert len(wire) == 1 and s.submission_phase(req.client_order_id) == "recorded"
    else:
        try:
            status = submit()
        except PermissionError:
            assert case in ("halt", "revision")
        else:
            assert status.broker_status == "not_submitted"
        assert (
            not wire
            and s.submission_phase(req.client_order_id) == "retired_before_send"
        )
        s.require_known_outcomes()
    assert s._confirmed_exit is None and s.kill_switch.status().state == "halted"


@pytest.mark.parametrize(
    "method,redirects", [("GET", False), ("POST", True), ("PATCH", False)]
)
def test_write_guard_scope(simulated, monkeypatch, method, redirects):
    """最后一道检查只适用于明确禁止重定向的单次提交，其他路径在网络前拒绝。"""
    s, *_ = simulated
    provider = s.broker.session
    request = type(provider).request.__get__(provider)

    def unexpected(*args, **kwargs):
        """断言错误的调用未进入传输。"""
        pytest.fail("invalid request attempted")

    monkeypatch.setattr(requests.Session, "send", unexpected)
    with pytest.raises(ValueError, match="发送前检查"):
        request(
            method,
            "https://paper-api.alpaca.markets/v2/orders",
            allow_redirects=redirects,
            before_write=unexpected,
        )


def test_one_overnight_batch(simulated, monkeypatch):
    """同一报价批按响应标的归属，不得用别的票或前一轮补价。"""
    s, *_ = simulated
    b = s.broker
    b.overnight = b.overnight.model_copy(update={"symbols": ("AAA", "BBB")})
    calls = []

    def answer(method, url, **kwargs):
        """第一轮返回两只，第二轮缺少一只并保持另一只的时钟。"""
        calls.append(kwargs["params"])
        observed = s.clock.at.isoformat()
        quotes = dict(BBB=dict(bp=23, ap=24, t=observed))
        if len(calls) == 1:
            quotes["AAA"] = dict(bp=100, ap=101, t=observed)
        if len(calls) == 3:
            quotes["CCC"] = dict(bp=30, ap=31, t=observed)
        reply = requests.Response()
        reply.status_code = 200
        reply._content = json.dumps(dict(quotes=quotes)).encode()
        return reply

    monkeypatch.setattr(b.session, "request", answer)
    first = b.decision_quotes(["AAA", "BBB"])
    assert (first["AAA"].ask, first["BBB"].bid) == (101, 23)
    assert b.decision_quotes(["AAA", "BBB"]) == {"BBB": first["BBB"]}
    with pytest.raises(ValueError, match="范围"):
        b.decision_quotes(["AAA", "BBB"])
    assert calls == [dict(symbols="AAA,BBB", feed="overnight")] * 3
