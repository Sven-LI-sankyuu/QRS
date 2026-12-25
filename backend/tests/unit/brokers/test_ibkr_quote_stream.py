"""核对 IBKR 行情订阅、部分发包、迟到回报及重连的行为。"""

import queue
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
from qrs.data.instruments.market_data_contracts import MarketDataConfig
from qrs.data.instruments.subscription import InstrumentSubscription

pytest.importorskip("vnpy_ib")
from qrs.brokers.adapters.ibkr.ibkr_market_data import IbkrMarketData  # noqa: E402
from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession  # noqa: E402


def session(monkeypatch):
    """使用真实分派器和接收队列，仅替换对外发送和限速等待。"""
    output = queue.Queue()
    cfg = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=4002, client_id=8, account="DUTEST"
    )
    api = BrokerSession(cfg, output)
    api.client = Mock()
    api.client.isConnected.return_value = True
    api.reserve_market_subscriptions = Mock()
    specs = [
        InstrumentSubscription(instrument_id=k, symbol=k, con_id=j)
        for j, k in enumerate("ABCD", 1)
    ]
    market = IbkrMarketData(
        api,
        {r.con_id: object() for r in specs},
        MarketDataConfig(provider="ibkr", feed="realtime"),
        output,
    )
    monkeypatch.setattr(market, "_pace", lambda enabled: None)
    return api, market, specs, output


def test_rotation_preserves_twelve_slices_and_stops_late_quotes(monkeypatch):
    """在第七片之前切换报价，仍发布原成交线十二片，清除旧请求缓存。"""
    api, market, (a, b, c, _), output = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a, b])
    bar = next(k for k, v in market.request_kinds.items() if v == "five_second_bar")
    quotes = {
        v.instrument_id: k
        for k, v in market.requests.items()
        if market.request_kinds[k] == "quote"
    }
    base = int(datetime(2026, 11, 25, 15, tzinfo=UTC).timestamp())
    for n in range(13):
        if n == 6:
            market.update_subscriptions([a], quotes=[a, c])
        api.realtimeBar(bar, base + 5 * n, 99, 102, 98, 100, 2, 100, 1)
    assert (
        api.client.reqRealTimeBars.call_count == 1
        and not api.client.cancelRealTimeBars.called
    )
    assert api.reserve_market_subscriptions.call_args_list[0].args == (1,)
    assert api.reserve_market_subscriptions.call_args_list[1].args == (0,)
    assert all(
        v.kwargs == {"total": 3}
        for v in api.reserve_market_subscriptions.call_args_list
    )
    assert market.requests[quotes["A"]] == a and set(market.instruments) == {"A"}
    minutes = [v for kind, v in output.queue if kind == "bar"]
    assert (
        len(minutes) == 1 and minutes[0].volume == 24 and minutes[0].transactions == 12
    )
    assert quotes["B"] not in api.quotes
    api.tickPrice(quotes["B"], 1, 12, None)
    api.tickSize(quotes["B"], 0, 1)
    api.marketDataType(quotes["B"], 3)
    assert not any(k in {"quote", "market_failure"} for k, _ in output.queue)
    for side, price in [(1, 10), (2, 11)]:
        api.tickPrice(quotes["A"], side, price, None)
    assert not any(k == "quote" for k, _ in output.queue)
    api.marketDataType(quotes["A"], 1)
    q = [v for k, v in output.queue if k == "quote"]
    assert len(q) == 1 and (q[0].bid, q[0].ask) == (10, 11)
    market.close()
    assert not (market.requests or api.quotes)
    api.reserve_market_subscriptions.assert_called_with(0, total=0)


def test_preflight_and_partial_send_failure(monkeypatch):
    """预检失败保持原集合，中途发包失败要求关闭连接，新会话从空请求重建。"""
    api, market, (a, b, c, _), _ = session(monkeypatch)
    market.start([a])
    before = dict(market.requests)
    with pytest.raises(ValueError):
        market.update_subscriptions([a], quotes=[b, b])
    api.reserve_market_subscriptions.side_effect = ValueError("额度不足")
    with pytest.raises(ValueError, match="额度不足"):
        market.update_subscriptions([a], quotes=[c])
    assert market.requests == before and not api.client.cancelMktData.called
    api.reserve_market_subscriptions.side_effect = None
    api.client.reqMktData.side_effect = OSError("发送中断")
    with pytest.raises(OSError):
        market.update_subscriptions([a], quotes=[b])
    with pytest.raises(RuntimeError, match="重建"):
        market.update_subscriptions([a], quotes=[b])
    api.client.isConnected.return_value = False
    market.close()
    assert not market.requests
    new, market2, (aa, bb, _, _), output = session(monkeypatch)
    market2.update_subscriptions([aa], quotes=[bb])
    assert all(not entry["prices"] for entry in new.quotes.values())
    assert len(market2.requests) == 2 and not any(k == "quote" for k, _ in output.queue)


def test_delayed_type_and_disconnect_fail_with_no_quote(monkeypatch):
    """已撤请求的类型回报可忽略，活动请求收到延迟类型或断线必须报告故障。"""
    api, market, (a, b, _, _), output = session(monkeypatch)
    market.update_subscriptions([], quotes=[a])
    number = next(iter(market.requests))
    api.marketDataType(number, 3)
    assert (
        "market_failure",
        {"reason": "ibkr_non_realtime", "request": number, "data_type": 3},
    ) in output.queue
    api.connectionClosed()
    with pytest.raises(RuntimeError, match="中断"):
        api.wait_for(set(), 0)
    api.client.isConnected.return_value = False
    with pytest.raises(ConnectionError, match="断开"):
        market.update_subscriptions([], quotes=[b])
    assert not any(k == "quote" for k, _ in output.queue)


def test_source_silence_and_caller_time_budgets():
    """同一观测水位允许两种策略独立判断时效，恢复只在新的有效事实到来时发生。"""
    from datetime import timedelta

    from qrs.data.quality.stream import StreamHealth

    t = datetime.now(UTC)
    fast, slow = StreamHealth(t), StreamHealth(t)
    for stream in (fast, slow):
        assert stream.observe(t, t, None)["state"] == "live"
    assert (
        fast.check_age(t + timedelta(seconds=5), timedelta(seconds=2))["state"]
        == "stale"
    )
    assert slow.check_age(t + timedelta(seconds=5), timedelta(minutes=10)) is None
    assert fast.check_age(t + timedelta(minutes=1), timedelta(seconds=2)) is None
    assert fast.snapshot(t + timedelta(seconds=60))["age_seconds"] == 60
    assert fast.observe(t, t + timedelta(seconds=60), timedelta(seconds=2)) is None
    repaired = fast.observe(
        t + timedelta(seconds=61), t + timedelta(seconds=61), timedelta(seconds=2)
    )
    assert repaired["previous"] == "stale" and repaired["outage_seconds"] > 0


def test_bad_stream_isolated_retry_and_recovery(monkeypatch):
    """临时错误、坏切片与坏价格不污染另一合约，退避到期时换请求号，从新数据恢复。"""
    import qrs.brokers.adapters.ibkr.ibkr_market_data as feed

    api, market, (a, b, c, _), output = session(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(feed.time, "monotonic", lambda: clock[0])
    market.update_subscriptions([a], quotes=[a, b, c])
    req = {
        v.instrument_id: k
        for k, v in market.requests.items()
        if market.request_kinds[k] == "quote"
    }
    bar = next(
        k for k in market.requests if market.request_kinds[k] == "five_second_bar"
    )
    api.error(req["A"], 0, 420, "temporary request failure")
    assert market.health[
        req["A"]
    ].state == "unavailable" and market.cooling_quotes() == {"A"}
    api.realtimeBar(bar, 1795100400, 20, 10, 19, 20, 1, 20, 1)
    assert market.health[bar].state == "invalid"
    for code in (req["B"], req["C"]):
        api.marketDataType(code, 1)
        api.tickPrice(code, 1, 10, None)
        api.tickPrice(code, 2, 11, None)
    assert market.health[req["B"]].state == market.health[req["C"]].state == "live"
    market.update_subscriptions([a], quotes=[a, b, c])
    assert req["A"] in market.requests
    clock[0] += 6
    market.update_subscriptions([a], quotes=[a, b, c])
    new = next(
        k
        for k, v in market.requests.items()
        if v == a and market.request_kinds[k] == "quote"
    )
    assert new != req["A"] and req["A"] not in api.quotes
    api.marketDataType(new, 1)
    api.tickPrice(new, 1, 9, None)
    api.tickPrice(new, 2, 11, None)
    assert market.health[new].state == "live" and api.failure is None
    market.disconnected("test")
    api.tickPrice(new, 1, 12, None)
    assert all(s.state == "disconnected" for s in market.health.values())
    assert any(
        k == "market_health" and v.get("scope") == "connection" for k, v in output.queue
    )


def test_reconnect_backoff_and_authentication_failure(monkeypatch):
    """对断开传输逐步退避并换连接代次，身份错误保留原文且不能无限重登。"""
    import qrs.brokers.adapters.ibkr.ibkr_market_connection as reconnect

    sessions = [Mock() for _ in range(9)]
    for api in sessions:
        api.transport_lost = True
    for api in sessions[:8]:
        api.start.side_effect = ConnectionError("offline")
    factory = Mock(side_effect=sessions)
    monkeypatch.setattr(reconnect, "BrokerSession", factory)
    sleep = Mock()
    monkeypatch.setattr(reconnect.time, "sleep", sleep)
    consumer, notice = Mock(), Mock()
    reconnect.run_market_connection(Mock(), consumer, notice)
    assert [c.args[0] for c in sleep.call_args_list] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert all(api.close.call_count == 1 for api in sessions)
    consumer.assert_called_once_with(sessions[-1])
    bad = Mock(transport_lost=False)
    bad.start.side_effect = ValueError("账户身份错误")
    monkeypatch.setattr(reconnect, "BrokerSession", Mock(return_value=bad))
    with pytest.raises(ValueError, match="身份"):
        reconnect.run_market_connection(Mock(), consumer, notice)
    bad.close.assert_called_once()


def test_data_type_switch_is_per_connection(monkeypatch):
    """同一连接在行情类型变化时才发送设置，每只合约仍需券商独立确认。"""
    api, _, _, _ = session(monkeypatch)
    for request, kind in enumerate((1, 1, 3, 3, 1), 10):
        api.subscribe(request, object(), kind)
    assert [call.args[0] for call in api.client.reqMarketDataType.call_args_list] == [
        1,
        3,
        1,
    ]
    assert api.client.reqMktData.call_count == 5
    assert all("data_type" not in row for row in api.quotes.values())


def test_invalid_numbers_are_journalable_and_do_not_enable_stale_quotes(monkeypatch):
    """非有限原值可写入严格 JSON，陈旧双边不会重新进入消费者的可用报价。"""
    import json
    from datetime import timedelta

    api, market, (a, _, _, _), out = session(monkeypatch)
    market.update_subscriptions([], quotes=[a])
    request = next(iter(market.requests))
    market.poll_health(quote_age=3, minute_age=60)
    api.marketDataType(request, 1)
    api.tickPrice(request, 1, float("nan"), None)
    api.tickPrice(request, 2, 10, None)
    assert market.health[request].state == "invalid"
    problems = [
        v for k, v in out.queue if k == "market_health" and v["state"] == "invalid"
    ]
    assert len(problems) == 1 and "nan" in json.dumps(problems, allow_nan=False)
    api.tickPrice(request, 1, 9, None)
    api.quotes[request]["prices"]["1"]["received_at"] = (
        datetime.now(UTC) - timedelta(minutes=1)
    ).isoformat()
    api.tickPrice(request, 2, 10, None)
    assert market.health[request].state == "stale" and not any(
        k == "quote" for k, _ in out.queue
    )
    api.realtimeBar(request, 1795100400, 11, 11, 11, 11, 0, 11, 0)
    assert list(out.queue)[-1][0] == "market_unmatched_bar"
    api.tickPrice(request, 1, 9.5, None)
    assert [k for k, _ in list(out.queue)[-2:]] == ["quote", "market_health"]
    assert market.health[request].state == "live"


def test_step_quota_and_preemption(monkeypatch):
    """共享额度不足不拆旧席，取消后一拍按最新意图补位。"""
    from qrs.brokers.adapters.ibkr.ibkr_session import MarketLinesBusy

    api, market, (a, b, c, d), output = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a, b])
    old = next(k for k, r in market.requests.items() if r == b)
    api.reserve_market_subscriptions.side_effect = MarketLinesBusy("busy")
    market.advance_subscriptions([a], quotes=[a, c], priority=["A"])
    assert old in market.requests and not api.client.cancelMktData.called
    api.reserve_market_subscriptions.side_effect = None
    market.advance_subscriptions([a], quotes=[a, d], priority=["A", "D"])
    api.client.cancelMktData.assert_called_once_with(old)
    assert market.active_quotes() == {"A"}
    api.marketDataType(old, 1)
    api.tickPrice(old, 1, 1, None)
    market._last_change = 0
    market._quota_due.clear()
    market.advance_subscriptions([a], quotes=[a, c], priority=["A", "C"])
    assert market.active_quotes() == {"A", "C"}
    assert old not in api.quotes
    assert sum(k == "quote" for k, _ in output.queue) == 0
    assert (
        max(c.kwargs["total"] for c in api.reserve_market_subscriptions.call_args_list)
        == 3
    )


def test_async_history_isolated_and_late(monkeypatch):
    """未到限速时不等待，空回执与尚未完成不同，迟到响应不复用。"""
    from datetime import timedelta
    from types import SimpleNamespace

    api, market, (a, b, _, _), out = session(monkeypatch)
    market.contracts[a.con_id] = SimpleNamespace(symbol=a.symbol, conId=a.con_id)
    market.start([a])
    end = datetime.now(UTC).replace(second=0, microsecond=0)
    start = end - timedelta(minutes=1)
    request = market.begin_history("A", start, end)
    assert request is not None and market.begin_history("A", start, end) is None
    assert market.poll_history(request, "A", start, end) is None
    api.historicalDataEnd(request, "", "")
    assert market.poll_history(request, "A", start, end) == []
    api.historicalDataEnd(request, "", "")
    assert request not in api.history_requests
    assert any(k == "market_history_response" and r["bars"] == [] for k, r in out.queue)


def test_step_interrupted_requires_rebuild(monkeypatch):
    """中断时不把拆换过程误判为完整成功。"""
    api, market, (a, b, _, _), _ = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a])
    market.advance_subscriptions([a], quotes=[b])
    api.client.isConnected.return_value = False
    with pytest.raises(ConnectionError):
        market.advance_subscriptions([a], quotes=[b])
    assert not market.active_quotes()


def test_decision_snapshot_independent_of_older_wake(monkeypatch):
    """未消费旧个股消息不影响资金报价，截面之后到达的价格留待下一次。"""
    from datetime import timedelta

    from qrs.data.instruments.clock import SimulationClock

    api, market, (a, b, c, _), output = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a, b])
    ids = {
        r.symbol: k
        for k, r in market.requests.items()
        if market.request_kinds[k] == "quote"
    }
    for req in ids.values():
        api.marketDataType(req, 1)
        api.tickPrice(req, 1, 99, None)
        api.tickPrice(req, 2, 100, None)
    assert output.qsize() > 0
    clock = SimulationClock(datetime.now(UTC))
    _, prices, frame = market.decision_quotes(["A", "B", "C"], clock, 10)
    assert (
        set(prices) == {"A", "B"} and frame["items"]["C"]["reason"] == "not_subscribed"
    )
    assert frame["items"]["B"]["request"] == ids["B"]
    api.tickPrice(ids["B"], 2, 102, None)
    assert prices["B"].ask == 100
    clock.advance(datetime.now(UTC))
    assert market.decision_quotes(["B"], clock, 10)[1]["B"].ask == 102
    clock.advance(clock.now() + timedelta(seconds=11))
    assert (
        market.decision_quotes(["B"], clock, 10)[2]["items"]["B"]["reason"]
        == "age_limit"
    )
    market.update_subscriptions([a], quotes=[a, c])
    api.tickPrice(ids["B"], 2, 104, None)
    assert "B" not in market.decision_quotes(["B"], clock, 10)[1]
    market.disconnected("io")
    with pytest.raises(ConnectionError):
        market.decision_quotes(["A"], clock, 10)


def test_silent_quote_ineligible_without_recycling(monkeypatch):
    """仅卖侧更新不能延长买侧时效；静默期间保持原席，明确拒绝仍进入退避。"""
    from datetime import timedelta

    from qrs.data.instruments.clock import SystemClock

    api, market, (a, *_), _ = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a])
    req = next(k for k, v in market.request_kinds.items() if v == "quote")
    api.marketDataType(req, 1)
    api.tickPrice(req, 1, 98, None)
    api.tickPrice(req, 2, 100, None)
    market._sent[req] -= timedelta(seconds=30)
    old = datetime.now(UTC) - timedelta(seconds=11)
    api.quotes[req]["prices"]["1"]["received_at"] = old.isoformat()
    market.health[req].last_valid_at = old
    api.tickPrice(req, 2, 101, None)
    market.poll_health(quote_age=10, minute_age=120)
    for _ in range(30):
        market.advance_subscriptions([a], quotes=[a], priority=["A"])
    assert (
        req in market.requests
        and not market.decision_quotes(["A"], SystemClock(), 10)[1]
    )
    api.tickPrice(req, 1, 99, None)
    assert market.decision_quotes(["A"], SystemClock(), 10)[1]["A"].bid == 99
    market.request_failed(req, "ibkr_10197")
    assert not market.decision_quotes(["A"], SystemClock(), 10)[1]
    assert market._retry[("A", "quote")][0] == 1


@pytest.mark.parametrize("recovered", [True, False])
def test_silent_critical_quote_renewal(monkeypatch, recovered):
    """保护席静默只作一次有界刷新；申请额度间恢复保留原请求，无首报不反复拆订。"""
    from datetime import timedelta

    from qrs.data.instruments.clock import SystemClock

    api, market, (a, b, *_), _ = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a, b])
    reqs = {
        v.instrument_id: r
        for r, v in market.requests.items()
        if market.request_kinds[r] == "quote"
    }
    for r in reqs.values():
        api.marketDataType(r, 1)
        api.tickPrice(r, 1, 98, None)
        api.tickPrice(r, 2, 100, None)
        past = datetime.now(UTC) - timedelta(seconds=25)
        market._sent[r] = past
        market.health[r].last_valid_at = past
        market.health[r].change("stale", past + timedelta(seconds=11), "age_limit")
    old = reqs["A"]

    def step():
        """跳过网络等待，保留真实代次检查。"""
        market._last_change = 0
        market.advance_subscriptions([a], quotes=[a, b], priority=["A"])

    if recovered:

        def recover(*args, **kwargs):
            """在预留线路时收到恢复回报。"""
            api.tickPrice(old, 1, 99, None)
            api.tickPrice(old, 2, 101, None)

        api.reserve_market_subscriptions.side_effect = recover
    step()
    assert reqs["B"] in market.requests
    if recovered:
        assert old in market.requests
        assert market.decision_quotes(["A"], SystemClock(), 10)[1]["A"].bid == 99
        return
    assert old not in market.requests
    step()
    new = next(
        r
        for r, v in market.requests.items()
        if v.instrument_id == "A" and market.request_kinds[r] == "quote"
    )
    api.tickPrice(old, 1, 99, None)
    assert not market.decision_quotes(["A"], SystemClock(), 10)[1]
    market._sent[new] = past
    market.health[new].change("stale", past, "age_limit")
    for _ in range(20):
        step()
    assert new in market.requests
    api.marketDataType(new, 1)
    api.tickPrice(new, 1, 97, None)
    api.tickPrice(new, 2, 100, None)
    assert market.decision_quotes(["A"], SystemClock(), 10)[1]["A"].bid == 97


@pytest.mark.parametrize("code", [354, 10089, 10197])
def test_permission_and_competing_sessions_do_not_recycle(monkeypatch, code):
    """权限和会话冲突禁止重复申请或用已失效请求上的迟到行情解锁。"""
    import qrs.brokers.adapters.ibkr.ibkr_market_data as feed
    from qrs.data.instruments.clock import SystemClock

    api, market, (a, *_), output = session(monkeypatch)
    market.update_subscriptions([], quotes=[a])
    req = next(iter(market.requests))
    api.error(req, 0, code, "non-transient")
    monkeypatch.setattr(feed.time, "monotonic", lambda: 1e12)
    api.marketDataType(req, 1)
    api.tickPrice(req, 1, 98, None)
    api.tickPrice(req, 2, 100, None)
    for _ in range(3):
        market.advance_subscriptions([], quotes=[a], priority=["A"])
        market.update_subscriptions([], quotes=[a])
    assert list(market.requests) == [req] and market.cooling_quotes() == {"A"}
    assert not market.decision_quotes(["A"], SystemClock(), 10)[1]
    mode = "verify_session" if code == 10197 else "verify_subscription"
    assert any(
        k == "market_health" and r.get("recovery") == mode for k, r in output.queue
    )


def test_recovery_requires_new_quotes(monkeypatch):
    """保留订阅不保留旧价。丢失订阅后同一连接不能自动恢复。"""
    from qrs.data.instruments.clock import SystemClock

    api, market, (a, *_), _ = session(monkeypatch)
    market.update_subscriptions([], quotes=[a])
    req = next(iter(market.requests))
    api.marketDataType(req, 1)
    api.tickPrice(req, 1, 98, None)
    api.tickPrice(req, 2, 100, None)
    assert market.decision_quotes(["A"], SystemClock(), 10)[1]
    api.error(-1, 0, 1102, "maintained")
    api.tickPrice(req, 2, 101, None)
    assert not market.decision_quotes(["A"], SystemClock(), 10)[1]
    api.tickPrice(req, 1, 99, None)
    assert market.decision_quotes(["A"], SystemClock(), 10)[1]["A"].bid == 99
    api.error(-1, 0, 1101, "lost")
    api.error(-1, 0, 1102, "restored")
    with pytest.raises(ConnectionError):
        market.decision_quotes(["A"], SystemClock(), 10)
    with pytest.raises(ConnectionError):
        market.update_subscriptions([], quotes=[a])


def test_verified_conflict_reprobe(monkeypatch):
    """跨连接、旧授权和迟到回调不能解除挂起，新请求必须收到双边价格。"""
    from qrs.brokers.adapters.ibkr import ibkr_market_data as feed
    from qrs.data.instruments.clock import SystemClock

    api, market, (a, *_), _ = session(monkeypatch)
    market.update_subscriptions([], quotes=[a])
    req = next(iter(market.requests))
    api.error(req, 0, 10197, "conflict")
    options = dict(
        connection=market.connection_id,
        request=req,
        checked_at=datetime.now(UTC),
        conflict_cleared=True,
        entitlement_verified=True,
    )
    for key, value in [
        ("connection", "other"),
        ("request", req + 1),
        ("conflict_cleared", False),
        ("entitlement_verified", False),
    ]:
        with pytest.raises(PermissionError):
            market.confirm_session(**{**options, key: value})
    market.confirm_session(**options)
    with pytest.raises(PermissionError):
        market.confirm_session(**options)
    monkeypatch.setattr(feed.time, "monotonic", lambda: 1e12)
    market.update_subscriptions([], quotes=[a])
    new = next(iter(market.requests))
    assert new != req
    api.tickPrice(req, 1, 95, None)
    api.marketDataType(new, 1)
    api.tickPrice(new, 2, 100, None)
    assert not market.decision_quotes(["A"], SystemClock(), 10)[1]
    api.tickPrice(new, 1, 99, None)
    assert market.decision_quotes(["A"], SystemClock(), 10)[1]["A"].bid == 99


def test_bar_receipts_survive_duplicate_and_correction(monkeypatch):
    """实收时刻独立于片段起点和分钟交付，重复保留首收，更正保留两份时间。"""
    from datetime import timedelta

    from qrs.brokers.adapters.ibkr import ibkr_session

    api, market, (a, *_), output = session(monkeypatch)
    market.update_subscriptions([a])
    key = next(k for k, v in market.request_kinds.items() if v == "five_second_bar")
    base = datetime(2026, 11, 25, 15, tzinfo=UTC)
    local = Mock()
    monkeypatch.setattr(ibkr_session, "datetime", local)

    def deliver(n, offset, price=100):
        """用可复核时钟经实际回调送入本地队列。"""
        local.now.return_value = base + timedelta(seconds=offset)
        api.realtimeBar(
            key, int(base.timestamp()) + n * 5, 99, 102, 98, price, 2, 100, 1
        )

    for n in range(12):
        deliver(n, n * 5 + 6)
        if n == 2:
            deliver(n, 17)
    assert sum(k == "bar" for k, _ in output.queue) == 1
    deliver(12, 66)
    deliver(2, 67)
    (first,) = [v for k, v in output.queue if k == "market_bar_components"]
    assert first["request"] == key
    assert datetime.fromisoformat(first["callback_at"]) == base + timedelta(seconds=61)
    assert [datetime.fromisoformat(s["received_at"]) for s in first["slices"]] == [
        base + timedelta(seconds=n * 5 + 6) for n in range(12)
    ]
    assert not any(k == "market_slice_revision" for k, _ in output.queue)
    deliver(2, 68, price=101)
    (revision,) = [v for k, v in output.queue if k == "market_slice_revision"]
    assert revision["previous"] == first["slices"][2]
    assert datetime.fromisoformat(
        revision["current"]["received_at"]
    ) == base + timedelta(seconds=68)
    assert revision["current"]["close"] == 101
    assert [v.revision for k, v in output.queue if k == "bar"] == [False, True]


def test_cold_minutes_survive_repeated_silent_quotes(monkeypatch):
    """停机接续时多张静默持仓报价不应耗尽每一次补订机会。"""
    from datetime import timedelta

    api, market, (a, b, c, d), _ = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a, b])
    for _ in range(10):
        for req in list(market.requests):
            if market.request_kinds[req] != "quote":
                continue
            api.marketDataType(req, 1)
            api.tickPrice(req, 1, 98, None)
            api.tickPrice(req, 2, 100, None)
            past = datetime.now(UTC) - timedelta(seconds=25)
            market._sent[req] = past
            market.health[req].last_valid_at = past
            market.health[req].change(
                "stale", past + timedelta(seconds=11), "age_limit"
            )
        market._last_change = 0
        market.advance_subscriptions([a, c, d], quotes=[a, b], priority=["A", "B"])
    assert set(market.instruments) == {"A", "C", "D"}
    assert api.client.cancelMktData.called
