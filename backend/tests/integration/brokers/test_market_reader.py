"""在模拟网关核实行情专用连接不占发送者和账户查询锁。"""

from types import SimpleNamespace

import pytest

from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter
from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession


def broker(client=11):
    """独立登录只有一个登记账户，测试不会连接网关。"""
    return IBKRBrokerAdapter(
        config=dict(
            environment="paper",
            host="127.0.0.1",
            port=4012,
            account="DUTEST",
            profile_id="local",
            gateway_id="isolated",
            client_id=client,
            market_data_line_limit=60,
        ),
        allow_orders=True,
    )


@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "same",
        "occupied",
        "account_lock",
        "other",
        "different_contract",
        "orders",
        "lost",
    ],
)
def test_reader_isolated(monkeypatch, mode):
    """同一份已核行情可以交给发送者，重复客户号和任何身份差异都禁止移交。"""
    from qrs.brokers.adapters.ibkr.connection_profiles import ConnectionProfiles

    calls = []
    sender = broker()
    cfg = sender.config
    monkeypatch.setattr(ConnectionProfiles, "__init__", lambda self: None)
    monkeypatch.setattr(
        ConnectionProfiles,
        "all",
        lambda self: (
            [cfg, cfg.model_copy(update={"client_id": 12})]
            if mode == "occupied"
            else [cfg]
        ),
    )
    monkeypatch.setattr(
        BrokerSession, "snapshot", lambda *a: pytest.fail("不允许整户查询")
    )
    monkeypatch.setattr(
        BrokerSession, "start", lambda self: calls.append(self.clientid)
    )
    monkeypatch.setattr(
        BrokerSession, "close", lambda self: calls.append(-self.clientid)
    )
    if mode in ("same", "occupied"):
        with pytest.raises(PermissionError):
            sender.open_market_reader(11 if mode == "same" else 12)
        assert not calls
        return
    reader = sender.open_market_reader(12)
    assert calls == [12] and not reader.allow_orders
    assert (
        not reader.session.account_subscription_lease
        and reader.session.read_only_observer
    )
    assert not sender.session.owned and not reader.session.owned
    marker = SimpleNamespace(
        close=lambda: calls.append("release"), wake_account=calls.append
    )
    reader.market_stream = reader.session.market_provider = marker
    sender.instruments["A"] = reader.instruments["A"] = SimpleNamespace(con_id=42)
    for api in (sender, reader):
        monkeypatch.setattr(api.session.client, "isConnected", lambda: True)
    if mode == "account_lock":
        reader.session.account_subscription_lease = object()
    elif mode == "other":
        reader.config = cfg.model_copy(update={"account": "DUOTHER", "client_id": 12})
    elif mode == "different_contract":
        sender.instruments["A"] = SimpleNamespace(con_id=7)
    elif mode == "orders":
        reader.allow_orders = True
    elif mode == "lost":
        reader.session.failure = "disconnected"
    if mode != "ok":
        with pytest.raises(PermissionError):
            sender.attach_market_reader(reader)
        assert sender.market_stream is None
        return
    sender.attach_market_reader(reader)
    assert sender.market_stream is marker and sender.session.market_provider is None
    sender.session._wake_market(account=True, reason="fill")
    assert calls[-1] == "fill"
    with pytest.raises(PermissionError):
        sender.attach_market_reader(reader)
    sender.close_market_stream()
    assert calls == [12, "fill", "release", -12]
    assert sender.market_stream is None and sender.session.market_provider is None
    assert reader.market_stream is None
    sender.session._wake_market(account=True, reason="late")
    assert calls[-1] == -12


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "limited",
        "no_gtc",
        "london",
        "closed",
        "no_route",
        "duplicate",
        "requalified",
        "half_day",
    ],
)
def test_trading_qualification(monkeypatch, fault):
    """真实可交易时段与日包逐只匹配。重用连接次日还须独立资格核对。"""
    from datetime import UTC, datetime

    from qrs.data.instruments.subscription import InstrumentSubscription

    api = broker()
    template = SimpleNamespace(
        required_order_types=("limit", "market", "stop"),
        requires_order_modification=True,
    )
    opened = datetime(2026, 12, 24, 14, 30, tzinfo=UTC)
    closed = opened.replace(hour=18 if fault != "half_day" else 21, minute=0)

    def qualify(symbol):
        """半日市对照，一次只改变一个条件。"""
        api.session.request_sequence += 1
        ident = 42 + (fault == "requalified" and bool(api.specs))
        contract = SimpleNamespace(
            conId=ident,
            symbol=symbol,
            secType="STK",
            currency="USD",
            primaryExchange="NASDAQ",
            exchange="SMART",
        )
        types = "MKT,LMT,STP,GTC,DAY"
        if fault == "limited":
            types = types.replace("STP,", "")
        if fault == "no_gtc":
            types = types.replace("GTC,", "")
        api.session.details[api.session.request_sequence] = [
            SimpleNamespace(
                contract=contract,
                timeZoneId="Europe/London" if fault == "london" else "US/Eastern",
                liquidHours="20261224:CLOSED"
                if fault == "closed"
                else "20261224:0930-20261224:1300;20261225:CLOSED",
                validExchanges="NYSE" if fault == "no_route" else "SMART,NYSE",
                orderTypes=types,
            )
        ]
        return (
            InstrumentSubscription(
                instrument_id=symbol + ".SMART", symbol=symbol, con_id=ident
            ),
            contract,
            [(0, 0.01)],
        )

    monkeypatch.setattr(api.session, "qualify", qualify)
    symbols = ["A", "A"] if fault == "duplicate" else ["A"]
    if fault == "requalified":
        api.symbol_spec("A")
    if fault:
        with pytest.raises(ValueError):
            api.require_regular_session(symbols, opened, closed, template)
    else:
        first = api.require_regular_session(symbols, opened, closed, template)
        assert first["A"]["liquid"] == "20261224:0930-20261224:1300"
        assert api.require_regular_session(symbols, opened, closed, template) == first
