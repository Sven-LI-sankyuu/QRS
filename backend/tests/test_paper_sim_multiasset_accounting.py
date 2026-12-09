"""独立手算多空现金、公司行动、期货保证金及逐日盯市。"""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from _stage3_fixtures import AT, quote, spec
from _stage3_fixtures import runtime_factory as runtime_factory

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import BrokerOrderRequest
from qrs.data.instruments.clock import SimulationClock


def order(broker, identity, side, quantity, reduce=False):
    """向模拟券商提交精确数量市价单。"""
    return broker.submit_order(
        BrokerOrderRequest(
            client_order_id=identity,
            symbol="A",
            side=side,
            quantity=quantity,
            order_type="market",
            reduce_only=reduce,
        )
    )


def test_short_cash_and_corporate_actions(tmp_path):
    """空两股100，回补90，融券费0.18，拆股分红及零价退市现金清算。"""
    clock = SimulationClock(AT)
    broker = PaperSimBroker(
        tmp_path / "short.db",
        {"A": spec()},
        initial_cash=1000,
        allow_short=True,
        borrow_rate="0.365",
        clock=clock,
    )
    broker.connect()
    broker.process_quote(quote())
    assert order(broker, "short", "sell", 2).state == "filled"
    snap = broker.account_snapshot()
    assert (snap.cash, snap.equity, snap.available_funds) == (1200, 1000, 900)
    clock.advance(AT + timedelta(days=1))
    broker.process_quote(quote(price=90, at=clock.now()))
    broker.settle("day-1")
    broker.settle("day-1")
    assert broker.account_snapshot().cash == D("1199.82")
    assert broker.account_snapshot().equity == D("1019.82")
    assert order(broker, "cover", "buy", 2, True).state == "filled"
    assert broker.account_snapshot().cash == D("1019.82")
    order(broker, "long", "buy", 2)
    broker.corporate_action("split", "A", split=D(2), dividend=D(1))
    assert broker.positions()[0].quantity == 4
    assert broker.positions()[0].average_price == 45
    assert broker.account_snapshot().equity == D("1021.82")
    broker.corporate_action("delist", "A", delist_price=0)
    assert broker.positions() == []
    assert broker.account_snapshot().equity == D("841.82")
    assert order(broker, "after-delisting", "buy", 1).state == "rejected"


def test_futures_netting(tmp_path):
    """两手×10乘数，10%保证金；涨5实现盯市100，融资费2.1。"""
    clock = SimulationClock(AT)
    s = spec().model_copy(
        update={
            "contract_size": D(10),
            "initial_margin_rate": D("0.1"),
            "maintenance_margin_rate": D("0.05"),
        }
    )
    broker = PaperSimBroker(
        tmp_path / "future.db",
        {"A": s},
        initial_cash=1000,
        account_type="margin_netting",
        financing_rate="0.365",
        clock=clock,
    )
    broker.connect()
    broker.process_quote(quote())
    assert order(broker, "entry", "buy", 2).state == "filled"
    assert broker.account_snapshot().cash == 1000
    assert broker.account_snapshot().available_funds == 800
    clock.advance(AT + timedelta(days=1))
    broker.process_quote(quote(price=105, at=clock.now()))
    assert broker.account_snapshot().equity == 1100
    broker.settle("day-1")
    assert broker.account_snapshot().cash == D("1097.9")
    assert broker.positions()[0].average_price == 105
    assert broker.account_snapshot().available_funds == D("887.9")
    order(broker, "exit", "sell", 2, True)
    assert broker.account_snapshot().cash == D("1097.9")
    assert broker.account_snapshot().available_funds == D("1097.9")
    assert sum(
        e.cash_amount
        for e in broker.fetch_statement_entries(AT, clock.now() + timedelta(seconds=1))
    ) == D("97.9")


def test_explicit_unsupported(tmp_path):
    """对冲持仓和缺失保证金参数在初始化时拒绝。"""
    with pytest.raises(ValueError, match="模式"):
        PaperSimBroker(tmp_path / "h.db", {"A": spec(account_mode="hedging")})
    with pytest.raises(ValueError, match="保证金率"):
        PaperSimBroker(tmp_path / "m.db", {"A": spec()}, account_type="margin_netting")


@pytest.mark.parametrize("scenario", ["futures", "split_dividend", "delisting"])
def test_nonfill_events_pass_canonical_accounting(runtime_factory, tmp_path, scenario):
    """原生盯市融资、拆股分红和零价退市经独立验账器逐日对平。"""
    from _stage3_case_helpers import FixtureTargetCore
    from test_event_clock_parity import FutureCore, timing

    from qrs.experiment.backtest.engines.qrs_parity.parity_bundle import (
        write_parity_bundle,
    )
    from qrs.experiment.backtest.engines.qrs_parity.parity_runner import (
        ParityBacktestRunner,
        ReplayEvent,
    )

    is_future = scenario == "futures"
    symbols = (
        {
            "A": spec().model_copy(
                update={
                    "contract_size": D(10),
                    "initial_margin_rate": D("0.1"),
                    "maintenance_margin_rate": D("0.05"),
                }
            )
        }
        if is_future
        else {"A": spec()}
    )
    rt = runtime_factory(
        FutureCore() if is_future else FixtureTargetCore(),
        name=scenario,
        symbols=symbols,
        **(
            {"account_type": "margin_netting", "financing_rate": "0.365"}
            if is_future
            else {}
        ),
    )
    features = (
        {"side": "sell"}
        if is_future
        else {"weights": {"A": "0.5"}, "timing": timing().model_dump(mode="json")}
    )
    second = AT + timedelta(days=1)
    events = [
        ReplayEvent(
            AT,
            (quote(),),
            input_version="fixed",
            available_at=AT,
            decision_id="open",
            features=features,
        ),
        ReplayEvent(
            AT + timedelta(seconds=10), (quote(at=AT + timedelta(seconds=10)),)
        ),
        ReplayEvent(AT + timedelta(seconds=11), session_date=AT.date().isoformat()),
    ]
    if is_future:
        events.append(ReplayEvent(second, (quote(price=95, at=second),), settle_days=1))
    else:
        action = dict(
            event_id="action",
            symbol="A",
            **(
                {"split": 2, "dividend": 1}
                if scenario == "split_dividend"
                else {"delist_price": 0}
            ),
        )
        events.append(ReplayEvent(second, corporate_actions=(action,)))
    if scenario != "delisting":
        signal = second + timedelta(seconds=1)
        closing = (
            {"side": "buy"}
            if is_future
            else {"weights": {}, "timing": timing(signal).model_dump(mode="json")}
        )
        price = 95 if is_future else 55
        events.extend(
            [
                ReplayEvent(
                    signal,
                    (quote(price=price, at=signal),),
                    input_version="fixed",
                    available_at=signal,
                    decision_id="close",
                    features=closing,
                ),
                ReplayEvent(
                    signal + timedelta(seconds=10),
                    (quote(price=price, at=signal + timedelta(seconds=10)),),
                ),
            ]
        )
    events.append(
        ReplayEvent(
            second + timedelta(seconds=20), session_date=second.date().isoformat()
        )
    )
    result = ParityBacktestRunner(rt).run(events, output=tmp_path / "native-cash")
    identity = dict(
        engine_id="qrs_parity",
        strategy_id="multifactor_portfolio_core",
        native_run_id=scenario,
        parameters={"k": 2, "buffer": 1},
        market="us_equity",
        symbols=["A"],
        timeframe="1d",
        requested_start=AT.isoformat(),
        requested_end=(AT + timedelta(days=2)).isoformat(),
        time_basis="utc",
        initial_capital="1000",
        currency="USD",
        currency_decimals=8,
        cost_model={
            "execution_model": "frozen_event_average_cost",
            "weights_constraints": {"gross_limit": 10, "net_limit": 10},
        },
    )
    verified = write_parity_bundle(
        result,
        identity=identity,
        specs=symbols,
        output=tmp_path / "bundle-cash",
        expected_sessions=[AT.date().isoformat(), second.date().isoformat()],
    )
    expected = {"futures": D("1098.1"), "split_dividend": D(1055), "delisting": D(500)}[
        scenario
    ]
    assert D(verified.daily_equity.iloc[-1].equity) == expected
    assert D(verified.daily_equity.iloc[-1].cash) == expected
    assert verified.cash_events is not None
    assert sum(map(D, verified.cash_events.amount)) == expected - 1000
    if scenario == "delisting":
        import hashlib
        import json

        import pandas as pd

        from qrs.experiment.artifacts.external_bundle import verify_external_bundle

        bundle = tmp_path / "bundle-cash"
        trades = pd.read_parquet(bundle / "trades.parquet")
        assert trades.iloc[0].exit_price == "0"
        trades["exit_reason"] = "signal"
        trades.to_parquet(bundle / "trades.parquet", index=False)
        meta = json.loads((bundle / "bundle_meta.json").read_text())
        item = next(
            row for row in meta["table_files"] if row["path"] == "trades.parquet"
        )
        item.update(
            bytes=(bundle / "trades.parquet").stat().st_size,
            sha256=hashlib.sha256((bundle / "trades.parquet").read_bytes()).hexdigest(),
        )
        (bundle / "bundle_meta.json").write_text(json.dumps(meta))
        with pytest.raises(ValueError, match="平仓价"):
            verify_external_bundle(bundle)


def test_average_cost_fragments_reconcile_daily_cash(tmp_path):
    """100和110各买一份，120卖一份时兑现15，130清仓后累计兑现40。"""
    from qrs.experiment.backtest.engines.qrs_parity.parity_bundle import (
        write_parity_bundle,
    )

    clock = SimulationClock(AT)
    broker = PaperSimBroker(
        tmp_path / "average.db", {"A": spec()}, initial_cash=1000, clock=clock
    )
    broker.connect()
    for number, (price, side) in enumerate([(100, "buy"), (110, "buy"), (120, "sell")]):
        clock.advance(AT + timedelta(seconds=number))
        broker.process_quote(quote(price=price, at=clock.now()))
        order(broker, f"fill-{number}", side, 1)

    def snapshot():
        """直接读取权威模拟账本，独立于规范包的现金重建函数。"""
        return dict(
            session_date=clock.now().date().isoformat(),
            **broker.account_snapshot().model_dump(mode="json"),
            quantities={p.symbol: str(p.quantity) for p in broker.positions()},
            marks={
                "A": {
                    "bid": str(broker.latest_quote("A").bid),
                    "ask": str(broker.latest_quote("A").ask),
                }
            },
        )

    daily = [snapshot()]
    clock.advance(AT + timedelta(days=1))
    broker.process_quote(quote(price=130, at=clock.now()))
    order(broker, "close", "sell", 1)
    daily.append(snapshot())
    result = dict(
        engine_id="qrs_parity",
        account_type="equity_cash",
        events=[],
        daily=daily,
        statements=[
            e.model_dump(mode="json")
            for e in broker.fetch_statement_entries(
                AT, clock.now() + timedelta(seconds=1)
            )
        ],
    )
    identity = dict(
        engine_id="qrs_parity",
        strategy_id="multifactor_portfolio_core",
        native_run_id="average",
        parameters={"k": 2, "buffer": 1},
        market="us_equity",
        symbols=["A"],
        timeframe="1d",
        requested_start=AT.isoformat(),
        requested_end=(AT + timedelta(days=2)).isoformat(),
        time_basis="utc",
        initial_capital="1000",
        currency="USD",
        currency_decimals=8,
        cost_model={"execution_model": "average_cost"},
    )
    verified = write_parity_bundle(
        result,
        identity=identity,
        specs=broker.symbols,
        output=tmp_path / "average-bundle",
        expected_sessions=[row["session_date"] for row in daily],
    )
    assert list(map(D, verified.daily_equity.cash)) == [1015, 1040]
    assert list(map(D, verified.daily_equity.equity)) == [1030, 1040]
    assert list(map(D, verified.daily_equity.unrealized_pnl)) == [15, 0]
    from copy import deepcopy

    damaged = deepcopy(result)
    damaged["daily"][-1]["equity"] = str(D(damaged["daily"][-1]["equity"]) + D("0.01"))
    with pytest.raises(ValueError, match="原生权益"):
        write_parity_bundle(
            damaged,
            identity=identity,
            specs=broker.symbols,
            output=tmp_path / "damaged-bundle",
            expected_sessions=[row["session_date"] for row in daily],
        )
