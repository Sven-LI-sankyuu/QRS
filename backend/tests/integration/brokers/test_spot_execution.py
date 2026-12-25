"""匿名现货协议，核对可用额、原单、费用和正式写出前的停单。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from qrs.brokers.adapters.binance.adapter import BinanceBroker
from qrs.brokers.contracts import BrokerOrderRequest
from qrs.config import Settings
from qrs.data.instruments.binance import BinanceInstrument


@pytest.fixture
def spot(tmp_path):
    """测试网身份只送至内存对端。规格和成交数量均由固定原件给定。"""
    now = datetime.now(UTC)
    stamp = int(now.timestamp() * 1000)
    pair = "AAAUSDT"
    raw = dict(
        symbol=pair,
        baseAsset="AAA",
        quoteAsset="USDT",
        status="TRADING",
        orderTypes=["LIMIT"],
        isSpotTradingAllowed=True,
        filters=[
            dict(filterType="LOT_SIZE", stepSize="0.1", minQty="0.1", maxQty="1000"),
            dict(
                filterType="PRICE_FILTER",
                tickSize="0.01",
                minPrice="0.01",
                maxPrice="500",
            ),
            dict(filterType="MIN_NOTIONAL", minNotional="10"),
        ],
    )
    rule = BinanceInstrument.from_exchange(
        raw, product="spot", revision="r1", effective_at=now - timedelta(days=1)
    )
    config = dict(
        settings=Settings(tmp_path, tmp_path / "db"),
        api_key="test",
        api_secret="offline",
        environment="paper",
        account_id="101",
        product="spot",
        instruments=[rule],
        allow_orders=True,
        testnet_authorized=True,
    )
    received = []
    order = dict(
        symbol=pair,
        orderId=123,
        clientOrderId="original",
        time=stamp,
        type="LIMIT",
        side="BUY",
        timeInForce="GTC",
        price="100",
        origQty="0.3",
        executedQty="0.1",
        cummulativeQuoteQty="10",
        status="PARTIALLY_FILLED",
    )
    trades = [
        dict(
            symbol=pair,
            id=n,
            time=stamp,
            orderId=122 + n,
            qty="0.1",
            price="100",
            quoteQty="10",
            isBuyer=True,
            commission="0.01",
            commissionAsset=currency,
        )
        for n, currency in enumerate(("USDT", "AAA", "BNB"), 1)
    ]

    def request(method, url, **kwargs):
        """只允许访问列出的协议路径，拒绝更换主机。"""
        base = "https://testnet.binance.vision/api/v3/"
        assert url.startswith(base) and not kwargs["allow_redirects"]
        path = url.removeprefix(base)
        if method != "GET":
            received.append((method, path))
        if method == "POST":
            assert kwargs["params"]["newClientOrderId"] == "original"
        result = {
            "exchangeInfo": {"symbols": [raw]},
            "account": dict(
                uid=101,
                canTrade=True,
                balances=[
                    dict(asset="USDT", free="30", locked="20"),
                    dict(asset="AAA", free=".2", locked=".1"),
                ],
            ),
            "ticker/bookTicker": dict(symbol=pair, bidPrice="100", askPrice="101"),
            "openOrders": [],
            "order/test": {},
            "order": order,
            "myTrades": trades,
        }[path]
        return Mock(status_code=200, json=lambda: result)

    def connect():
        """重建客户端，不继承旧会话内的归属。"""
        broker = BinanceBroker(**config)
        broker.session.request = request
        broker.connect()
        return broker

    req = BrokerOrderRequest(
        symbol=rule.identity,
        side="buy",
        quantity=".3",
        limit_price=100,
        order_type="limit",
        time_in_force="gtc",
        client_order_id="original",
        submit_before=now + timedelta(minutes=2),
    )
    return connect, req, received, now, config


def test_spot_reconciliation(spot):
    """30 可用，20 冻结，另持 0.3。原票累计 0.1，重启按完整身份核对。"""
    connect, req, writes, now, _ = spot
    broker = connect()
    snapshot = broker.account_snapshot()
    assert (snapshot.cash, snapshot.available_funds, snapshot.equity) == (50, 30, 80)
    assert broker.positions()[0].quantity == D(".3")
    receipt = broker.submit_order(req)
    assert receipt.state == "partially_filled" and receipt.filled_quantity == D(".1")
    assert receipt.request == req
    broker.disconnect()
    new = connect()
    with pytest.raises(PermissionError):
        new.cancel_order(receipt.order_id)
    with pytest.raises(ValueError):
        new.order_status(
            receipt.order_id, req.model_copy(update=dict(quantity=D(".4")))
        )
    assert new.order_status(receipt.order_id, req) == receipt
    assert writes == [("POST", "order/test"), ("POST", "order")]
    entries = new.fetch_statement_entries(
        now - timedelta(seconds=1), now + timedelta(seconds=1)
    )
    assert sorted((e.currency, e.cash_amount) for e in entries) == [
        ("AAA", D("-.01")),
        ("BNB", D("-.01")),
        ("USDT", D("-10.01")),
        ("USDT", -10),
        ("USDT", -10),
    ]
    assert len({e.entry_id for e in entries}) == 5
    new.disconnect()


def test_spot_last_check(spot):
    """测试请求完成后停单，不可继续发正式请求。"""
    connect, req, writes, _, _ = spot
    broker = connect()
    result = broker.submit_checked(req, lambda: False)
    assert result.state == "canceled" and writes == [("POST", "order/test")]
    broker.disconnect()


def test_spot_reject_unsupported(spot):
    """数量步长、最低金额、冻结余额和同票替换不能由券商试错。"""
    connect, req, writes, _, config = spot
    broker = connect()
    for change in (
        dict(quantity=D(".15")),
        dict(quantity=D(".1"), limit_price=D(99)),
        dict(quantity=D(".4")),
        dict(side="sell", reduce_only=True),
        dict(replaces_order_id="AAAUSDT:123"),
        dict(order_type="market", limit_price=None),
    ):
        with pytest.raises(ValueError):
            broker.submit_order(req.model_copy(update=change))
    assert not writes
    for change in (dict(environment="live"), dict(product="usdt_perpetual")):
        with pytest.raises((ValueError, PermissionError)):
            BinanceBroker(**(config | change))
    broker.disconnect()


def test_settle_prior_position_and_stop_at_margin(spot):
    """单档逐仓先按标记重估，再付资金费，最后按唯一顺序处理同刻平仓。"""
    from qrs.brokers.adapters.simulated.perpetual import (
        MarginPosition,
        MarginTerms,
        mark_perpetual,
    )

    _, _, _, now, config = spot
    contract = config["instruments"][0].model_copy(update={"product": "usdt_perpetual"})
    terms = MarginTerms(
        instrument=contract,
        mode="isolated_one_way",
        revision="first",
        effective_at=now,
        end_exclusive=now + timedelta(hours=1),
        leverage=5,
        leverage_max=10,
        notional_cap=500,
        maintenance_rate=".05",
    )
    holding = MarginPosition(D(30), D(1), D(100))
    at = now + timedelta(minutes=1)
    settlement = dict(
        timestamp=at,
        available_at=at,
        symbol="AAAUSDT",
        funding_rate=".01",
        mark_price=110,
    )
    event = dict(
        sequence=1,
        at=at,
        mark=D(110),
        settlement=settlement,
        next_settlement=at,
        delta=D(-1),
        price=D(109),
        fee=D(".2"),
    )
    end, row = mark_perpetual(terms, holding, **event)
    assert row["before"]["initial"] == 22 and row["before"]["maintenance"] == D("5.5")
    assert row["funding"] == D("-1.1") and row["settled"]["equity"] == D("38.9")
    assert end.wallet == D("37.7") and end.quantity == 0
    for change, reason in [
        (dict(sequence=2), "缺口"),
        (dict(at=now - timedelta(seconds=1)), "失效"),
        (dict(at=terms.end_exclusive), "失效"),
        (dict(settlement=None), "覆盖缺失"),
        (
            dict(settlement=dict(settlement, available_at=at + timedelta(seconds=1))),
            "证据不足",
        ),
        (dict(mark=D(500)), "档位"),
        (dict(mark=D(70)), "强平执行证据"),
        (dict(settlement=dict(settlement, funding_rate=".32")), "强平执行证据"),
    ]:
        with pytest.raises(ValueError, match=reason):
            mark_perpetual(terms, holding, **(event | change))


def test_spot_release_contract(spot, tmp_path):
    """发布前查明测试网权限、现货产品及两个交易对的实际步长。"""
    from support.broker_fixtures import registered_manifest

    from qrs.brokers.configuration import BrokerConfiguration
    from qrs.deployment.releases.releases import _check_order_capabilities

    _, _, _, _, config = spot
    first = config["instruments"][0]
    rules = [first, first.model_copy(update=dict(base="BBB"))]
    settings, m = registered_manifest(tmp_path)
    params = dict(capital=1000, gross_exposure=0.25, frequency="1h", instruments=rules)
    broker = BrokerConfiguration(
        kind="binance",
        parameters=dict(
            product="spot",
            environment="paper",
            instruments=rules,
            testnet_authorized=True,
        ),
    )
    m = m.model_copy(
        update=dict(
            broker=broker,
            strategy_id="binance_spot_rank",
            strategy_parameters=params,
            symbols=tuple(r.identity for r in rules),
        )
    )
    _check_order_capabilities(settings, m)
    for change in (
        dict(testnet_authorized=False),
        dict(instruments=rules[:1]),
        dict(product="usdt_perpetual"),
    ):
        wrong = broker.model_copy(update={"parameters": broker.parameters | change})
        with pytest.raises((ValueError, PermissionError)):
            _check_order_capabilities(settings, m.model_copy(update={"broker": wrong}))
    with pytest.raises(ValueError, match="整户范围"):
        _check_order_capabilities(
            settings, m.model_copy(update={"broker": BrokerConfiguration(kind="mt5")})
        )
