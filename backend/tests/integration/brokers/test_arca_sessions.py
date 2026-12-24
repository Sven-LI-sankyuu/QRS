"""独立美元模拟账户覆盖交易所四段、跨午夜、暂停、节假日和保护期限。"""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from support.broker_fixtures import symbol_spec

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import (
    ArcaSession,
    BrokerOrderRequest,
    BrokerQuote,
    validate_order,
)
from qrs.brokers.orders.intent import OrderIntent
from qrs.brokers.orders.working import WorkingInstructions
from qrs.data.instruments.calendar import arca_bounds, arca_trade_date
from qrs.data.instruments.clock import SimulationClock

NY = ZoneInfo("America/New_York")
DAY = date(2026, 12, 23)
SOURCE = "test-fixture"


def window(segment, day=DAY):
    """声明本地实验使用的交易所。"""
    return ArcaSession(venue="ARCX", source=SOURCE, segment=segment, trading_day=day)


def test_sessions_holiday_dst_and_break():
    """休市不承接旧价，提前收市缩短常规和盘后，夏令时保持纽约时刻。"""
    for seg, (a, b) in dict(
        overnight=(21, 4), early=(4, 9), core=(9, 16), late=(16, 20)
    ).items():
        w = window(seg)
        begin, end = w.bounds
        assert (begin.hour, end.hour) == (a, b)
        assert w.contains(begin) and not w.contains(end)
        assert (
            arca_trade_date(begin)
            == DAY
            == arca_trade_date(end - timedelta(microseconds=1))
        )
    assert window("late", date(2026, 12, 24)).bounds[1].hour == 17
    with pytest.raises(ValueError, match="session_unavailable"):
        arca_bounds(date(2026, 12, 25), "overnight")
    with pytest.raises(ValueError, match="session_unavailable"):
        arca_bounds(date(2026, 12, 26), "core")
    assert arca_trade_date(datetime(2026, 12, 24, 22, tzinfo=NY)) == date(2026, 12, 24)
    assert arca_bounds(date(2027, 3, 15), "core")[0].astimezone(UTC).hour == 13
    assert arca_bounds(date(2027, 3, 12), "core")[0].astimezone(UTC).hour == 14
    assert not any(
        window(s).contains(datetime(2026, 12, 22, 20, 55, tzinfo=NY))
        for s in ("overnight", "early", "core", "late")
    )


def test_arca_local_book(tmp_path):
    """跨五个交易节点，检查撤单、部分成交、静默时段、首报和日界。"""
    late = window("late", date(2026, 12, 22))
    night = window("overnight")
    early = window("early")
    core = window("core")
    spec = symbol_spec().model_copy(
        update=dict(
            arca_segments=("late", "early", "overnight", "core"), arca_source=SOURCE
        )
    )
    clock = SimulationClock(late.bounds[0])
    kwargs = dict(
        database=tmp_path / "local.sqlite",
        symbols={"TEST": spec},
        initial_cash=1000,
        session_timezone="America/New_York",
        clock=clock,
    )
    broker = PaperSimBroker(**kwargs)
    broker.connect()

    def tick(w, at, enabled=True, price=10, volume=5):
        """只用明确可成交的新一段双边。"""
        clock.advance(at)
        broker.process_quote(
            BrokerQuote(
                symbol="TEST",
                bid=price,
                ask=price,
                observed_at=at,
                arca_session=w,
                trading_enabled=enabled,
                available_volume=volume,
            )
        )

    def buy(w, key, price=10):
        """禁止窗口外或跨段有效订单。"""
        return OrderIntent(
            client_order_id=key,
            symbol="TEST",
            side="buy",
            quantity=5,
            order_type="limit",
            limit_price=price,
            arca_session=w,
            effective_at=clock.now(),
            expires_at=w.bounds[1],
        ).to_broker_request(clock.now())

    tick(late, clock.now())
    request = buy(late, "first", 9)
    assert broker.submit_order(request).state == "open"
    with pytest.raises(ValueError, match="not_authorized"):
        validate_order(request, symbol_spec(), at=clock.now())
    with pytest.raises(ValueError, match="limit_day_only"):
        BrokerOrderRequest.model_validate(
            dict(request.model_dump(), time_in_force="gtc")
        )
    clock.advance(late.bounds[1])
    with pytest.raises(ValueError, match="outside_arca_session"):
        buy(late, "pause")
    clock.advance(night.bounds[0])
    with pytest.raises(ValueError, match="quote_unavailable"):
        broker.submit_order(buy(night, "old"))
    tick(night, clock.now(), volume=2)
    assert broker.order_history()[0].broker_status == "expired"
    trade = broker.submit_order(buy(night, "second"))
    assert trade.filled_quantity == 2
    broker.disconnect()
    broker = PaperSimBroker(**kwargs)
    broker.connect()
    tick(night, datetime(2026, 12, 23, 0, 0, tzinfo=NY), enabled=False)
    assert broker.open_orders()[0].filled_quantity == 2
    tick(night, clock.now() + timedelta(seconds=1))
    assert broker.order_status(trade.order_id, trade.request).filled_quantity == 5
    assert broker.account_snapshot().cash == 950
    tick(early, early.bounds[0], enabled=False)
    with pytest.raises(ValueError, match="quote_unavailable"):
        broker.submit_order(buy(early, "halt"))
    tick(early, clock.now() + timedelta(seconds=1))
    assert broker.submit_order(buy(early, "third", 9)).state == "open"
    tick(core, core.bounds[0], price=9)
    assert not broker.open_orders() and broker.account_snapshot().cash == 950
    assert broker.positions()[0].quantity == 5
    entries = broker.fetch_statement_entries(late.bounds[0], clock.now())
    assert [e.quantity for e in entries] == [2, 3]
    assert {arca_trade_date(e.occurred_at) for e in entries} == {DAY}
    broker.disconnect()


def test_protection_survives_activation_deadline(tmp_path):
    """长期止损在提交期限后仍要覆盖持仓，触发后核对净量。"""
    at = datetime(2026, 12, 22, 15, tzinfo=UTC)
    clock = SimulationClock(at)
    broker = PaperSimBroker(tmp_path / "local.db", {"TEST": symbol_spec()}, clock=clock)
    broker.connect()
    broker.process_quote(BrokerQuote(symbol="TEST", bid=10, ask=10, observed_at=at))
    assert (
        broker.submit_order(
            BrokerOrderRequest(
                client_order_id="buy",
                symbol="TEST",
                side="buy",
                quantity=1,
                order_type="market",
            )
        ).state
        == "filled"
    )
    stop = OrderIntent(
        client_order_id="guard",
        symbol="TEST",
        side="sell",
        quantity=1,
        order_type="stop",
        stop_price=9,
        reduce_only=True,
        time_in_force="gtc",
        effective_at=at,
        expires_at=at + timedelta(seconds=1),
    )
    work = WorkingInstructions({})
    work.add([stop])
    ticket = broker.submit_order(stop.to_broker_request(at))
    work.current[ticket.order_id] = stop.client_order_id
    clock.advance(at + timedelta(days=1))
    assert not work.expire(broker, {ticket.order_id: ticket})
    assert broker.open_orders() == [ticket]
    broker.process_quote(
        BrokerQuote(symbol="TEST", bid=8, ask=9, observed_at=clock.now())
    )
    assert broker.order_status(ticket.order_id, ticket.request).state == "filled"
    assert not broker.positions()
    broker.disconnect()


@pytest.fixture
def history_engine():
    """用原生历史引擎处理跨交易日的限价委托。"""
    from vnpy.trader.constant import Interval

    from qrs.experiment.backtest.engines.vnpy.signals import SignalBacktestingEngine
    from qrs.strategy.adapters.vnpy.signals import SignalPortfolio

    class Hold:
        """测试只注入明确的限价动作。"""

        def on_bar(self, context):
            """无新动作。"""
            return []

        def quote_symbols(self, features):
            """仅一项资产。"""
            return ("TEST",)

        def load_state(self, state):
            """空状态。"""

        def dump_state(self):
            """空状态。"""
            return {}

    class Template(SignalPortfolio):
        """实验注入单一资产。"""

        rule_factory = staticmethod(Hold)

    late = window("late", date(2026, 12, 22))
    night = window("overnight")
    engine = SignalBacktestingEngine(
        exchange="SMART", currency="USD", arca_source=SOURCE
    )
    symbol = "TEST.SMART"
    engine.set_parameters(
        vt_symbols=[symbol],
        interval=Interval.MINUTE,
        start=late.bounds[0],
        end=night.bounds[1],
        rates={symbol: 0},
        slippages={symbol: 0},
        sizes={symbol: 1},
        priceticks={symbol: 0.01},
        capital=1000,
    )
    engine.add_strategy(Template, {})
    engine.strategy.inited = engine.strategy.trading = True
    return engine, symbol, late, night


def test_history_expiry_checks_order_identity(history_engine):
    """旧客户身份不能撤单，到期时由共同委托逻辑撤销当前票。"""
    engine, _, late, _ = history_engine
    at = late.bounds[0].astimezone(UTC)
    expiry = at + timedelta(minutes=1)
    engine.working.add(
        [
            OrderIntent(
                client_order_id="current",
                symbol="TEST",
                side="buy",
                quantity=1,
                order_type="limit",
                limit_price=9,
                arca_session=late,
                effective_at=at,
                expires_at=expiry,
            )
        ]
    )
    quote = BrokerQuote(
        symbol="TEST",
        bid=10,
        ask=10,
        observed_at=at,
        arca_session=late,
        trading_enabled=True,
    )
    engine.consume(at, {}, None, {"TEST": quote})
    (ticket,) = engine.active_limit_orders
    request = engine.port.tickets[ticket].request
    stale = request.model_copy(update={"client_order_id": "old"})
    with pytest.raises(ValueError, match="历史委托条款冲突"):
        engine.port.cancel_order(ticket, request=stale)
    assert ticket in engine.active_limit_orders
    engine.consume(expiry, {}, None, {})
    assert not engine.active_limit_orders and not engine.trades
    assert engine.port.order_status(ticket, request).state == "canceled"


@pytest.mark.parametrize("volume", [None, (2, 3)])
def test_arca_history_uses_exchange_day(history_engine, volume):
    """同一日历日的晚间成交和次日盘前退出分别归入两个交易日，时间原件不变。"""
    from vnpy.trader.constant import Exchange
    from vnpy.trader.object import BarData

    engine, symbol, late, night = history_engine
    times = []
    for w, price, side, local in [
        (late, 10, "buy", datetime(2026, 12, 22, 19, 45, tzinfo=NY)),
        (night, 11, "sell", night.bounds[0]),
    ]:
        for i in range(2):
            at = (local + timedelta(minutes=i)).astimezone(UTC)
            quote = BrokerQuote(
                symbol="TEST",
                bid=price,
                ask=price,
                observed_at=at,
                arca_session=w,
                available_volume=volume[i] if volume else None,
                trading_enabled=True,
            )
            bar = BarData(
                symbol="TEST",
                exchange=Exchange.SMART,
                datetime=at,
                open_price=price,
                close_price=price,
                high_price=price,
                low_price=price,
                volume=100,
                gateway_name="HISTORY",
            )
            if not i:
                engine.working.add(
                    [
                        OrderIntent(
                            client_order_id=side,
                            symbol="TEST",
                            side=side,
                            quantity=5,
                            order_type="limit",
                            limit_price=price,
                            arca_session=w,
                            reduce_only=side == "sell",
                            effective_at=at,
                            expires_at=w.bounds[1],
                        )
                    ]
                )
            if not i or volume:
                times.append(at)
            engine.consume(at, {symbol: bar}, None, {"TEST": quote})
            if volume and not i:
                (ticket,) = engine.active_limit_orders.values()
                assert ticket.traded == 2 and ticket.volume == 5
            else:
                assert not engine.active_limit_orders
    daily = engine.calculate_result()
    assert list(daily.index) == [date(2026, 12, 22), DAY]
    assert list(daily.trade_count) == ([2, 2] if volume else [1, 1])
    assert [v.volume for v in engine.trades.values()] == (
        [2, 3, 2, 3] if volume else [5, 5]
    )
    assert len({v.vt_orderid for v in engine.trades.values()}) == 2
    assert list(daily.net_pnl) == [0, 5]
    assert [t.datetime for t in engine.trades.values()] == times
    assert engine.account_snapshot()["cash"] == 1005
