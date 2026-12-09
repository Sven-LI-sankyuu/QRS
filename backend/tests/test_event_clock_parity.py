"""同核心股票和期货双驱动、部分成交重启及历史时钟门禁验收。"""

from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest
from _stage3_fixtures import AT, quote, spec
from _stage3_fixtures import runtime_factory as runtime_factory

from qrs.brokers.contracts import BrokerOrderRequest
from qrs.brokers.orders.intent import OrderIntent
from qrs.experiment.backtest.engines.qrs_parity.parity_runner import (
    ParityBacktestRunner,
    ReplayEvent,
)
from qrs.strategy.composition.cross_sectional import (
    MultiFactorPortfolioCore,
    TopKBufferConstructor,
)
from qrs.strategy.definition.core import ExecutionTimingContract, TargetDecision
from qrs.strategy.runtime.driver import (
    GenericStrategyRuntimeAdapter,
)


def timing(at=AT):
    """冻结下一事件激活时刻。"""
    return ExecutionTimingContract(
        calendar="XNYS",
        signal_at=at,
        quote_visible_until=at,
        effective_at=at + timedelta(seconds=10),
        expires_at=at + timedelta(minutes=2),
    )


class FutureCore:
    """按冻结清单先开空后平仓，无引擎依赖。"""

    def on_bar(self, context):
        """下一事件激活净额期货意图。"""
        side = context.features["side"]
        return [
            OrderIntent(
                client_order_id=f"future-{side}",
                symbol="A",
                side=side,
                quantity=2,
                order_type="market",
                reduce_only=side == "buy",
                effective_at=context.decision_at + timedelta(seconds=10),
                expires_at=context.decision_at + timedelta(minutes=1),
            )
        ]


def economic(result):
    """比较经济字段及事件时间，忽略物理账户与流水随机身份。"""
    return [
        (
            r["kind"],
            r["symbol"],
            r["quantity"],
            r["price"],
            r["cash_amount"],
            r["occurred_at"],
        )
        for r in result
    ]


@pytest.mark.parametrize("future", [False, True])
def test_double_driver(runtime_factory, tmp_path, future):
    """同一事件序列经回放和部署驱动产生完全相同的经济结果。"""

    def build(name):
        """分别创建两个独立账户，使用同一个纯核心规则。"""
        if future:
            symbols = {
                "A": spec().model_copy(
                    update={
                        "contract_size": D(10),
                        "initial_margin_rate": D("0.1"),
                        "maintenance_margin_rate": D("0.05"),
                    }
                )
            }
            return runtime_factory(
                FutureCore(), name=name, symbols=symbols, account_type="margin_netting"
            )
        return runtime_factory(
            MultiFactorPortfolioCore(TopKBufferConstructor(1)), name=name
        )

    replay, live = build("replay"), build("live")
    features = (
        {"side": "sell"}
        if future
        else {"scores": {"A": 1, "B": 0}, "timing": timing().model_dump(mode="json")}
    )
    events = [
        ReplayEvent(
            AT,
            tuple(quote(s) for s in replay.symbols),
            input_version="fixture@1",
            available_at=AT,
            features=features,
            decision_id="first",
        ),
        ReplayEvent(
            AT + timedelta(seconds=10),
            tuple(quote(s, at=AT + timedelta(seconds=10)) for s in replay.symbols),
        ),
        ReplayEvent(AT + timedelta(seconds=11), session_date="2024-01-02"),
    ]
    result = ParityBacktestRunner(replay).run(events, output=tmp_path / "replay-result")
    for event in events:
        live.clock.advance(event.at)
        for q in event.quotes:
            live.session.broker.process_quote(q)
        for _ in range(3):
            orders = live.activate()
            if not orders or any(
                o.state in {"open", "partially_filled"} for o in orders
            ):
                break
        if event.decision_id:
            live.decide(
                features=event.features,
                input_version=event.input_version,
                available_at=event.available_at,
                decision_id=event.decision_id,
            )
    entries = live.session.broker.fetch_statement_entries(
        AT, live.clock.now() + timedelta(seconds=1)
    )
    assert economic(result["statements"]) == economic(
        [e.model_dump(mode="json") for e in entries]
    )
    assert result["daily"][0]["equity"] == str(
        live.session.broker.account_snapshot().equity
    )
    assert datetime.fromisoformat(result["daily"][0]["observed_at"]) == AT + timedelta(
        seconds=11
    )


def test_partial_sell_restart(runtime_factory):
    """卖十股仅成交四股时不买B，重启后只补余下六股且不重复发送。"""

    class SwitchCore:
        """按新目标一次性换仓。"""

        def decide(self, context):
            """输出完整B目标。"""
            return TargetDecision(weights={"B": 1}, timing=timing(context.decision_at))

    rt = runtime_factory(SwitchCore())
    broker = rt.session.broker
    for s in rt.symbols:
        broker.process_quote(quote(s))
    broker.submit_order(
        BrokerOrderRequest(
            client_order_id="seed",
            symbol="A",
            side="buy",
            quantity=10,
            order_type="market",
        )
    )
    rt.decide(
        features={}, input_version="frozen", available_at=AT, decision_id="switch"
    )
    rt.clock.advance(AT + timedelta(seconds=10))
    broker.process_quote(quote("A", at=rt.clock.now(), volume=4))
    broker.process_quote(quote("B", at=rt.clock.now()))
    assert rt.activate()[0].filled_quantity == 4
    assert {p.symbol: p.quantity for p in broker.positions()} == {"A": 6}
    assert broker.account_snapshot().cash == 400
    restarted = GenericStrategyRuntimeAdapter(
        SwitchCore(), rt.session, rt.store, symbols=rt.symbols
    )
    assert restarted.activate() == []
    assert len(broker.open_orders()) == 1
    rt.clock.advance(AT + timedelta(seconds=11))
    broker.process_quote(quote("A", at=rt.clock.now(), volume=6))
    assert restarted.activate()[0].request.symbol == "B"
    restarted.activate()
    restarted.activate()
    assert {p.symbol: p.quantity for p in broker.positions()} == {"B": 10}
    entries = broker.fetch_statement_entries(AT, rt.clock.now() + timedelta(seconds=1))
    assert len(entries) == 4


def test_no_future_or_stale_quote(runtime_factory, tmp_path):
    """回放时钟保持报价时效门禁，未来行情不得注入。"""
    rt = runtime_factory(FutureCore(), symbols={"A": spec()})
    with pytest.raises(ValueError, match="尚不可见"):
        ParityBacktestRunner(rt).run(
            [ReplayEvent(AT, (quote(at=AT + timedelta(seconds=1)),))],
            output=tmp_path / "bad",
        )


def test_generic_runtime_web_projection(runtime_factory):
    """通用核心产生的成交进入现有网页账户、持仓及成交接口。"""
    from fastapi.testclient import TestClient

    from qrs.api.app import create_app
    from qrs.deployment.query.deployment_history import DeploymentHistoryQuery
    from qrs.strategy.implementations.multifactor_portfolio_core import (
        RegisteredMultiFactorCore,
    )

    rt = runtime_factory(RegisteredMultiFactorCore(k=1, buffer=0), name="generic-web")
    for symbol in rt.symbols:
        rt.session.broker.process_quote(quote(symbol))
    rt.decide(
        features={
            "scores": {"A": 1, "B": 0},
            "timing": timing().model_dump(mode="json"),
        },
        input_version="frozen@1",
        available_at=AT,
        decision_id="first",
    )
    rt.clock.advance(AT + timedelta(seconds=10))
    for symbol in rt.symbols:
        rt.session.broker.process_quote(quote(symbol, at=rt.clock.now()))
    rt.activate()
    rt.observe()
    history = DeploymentHistoryQuery(rt.session.settings)
    view = history.view("generic-web", include_report=True)
    assert view.account["cash"] == 0 and view.account["equity"] == 1000
    assert len(view.executions) == 1
    assert view.positions[0]["quantity"] == 10
    response = TestClient(create_app(rt.session.settings)).get(
        "/api/deployments/generic-web"
    )
    assert response.status_code == 200, response.text
    assert response.json()["account"]["equity"] == 1000


def test_expired_intent_cannot_fill_on_new_quote(runtime_factory, tmp_path):
    """到期时刻的新行情不能先撮合旧意图再撤单。"""
    rt = runtime_factory(FutureCore(), name="expiry", symbols={"A": spec()})
    events = [
        ReplayEvent(
            AT,
            (quote(),),
            input_version="frozen",
            available_at=AT,
            features={"side": "sell"},
            decision_id="first",
        ),
        ReplayEvent(
            AT + timedelta(seconds=10),
            (quote(at=AT + timedelta(seconds=10), volume=0),),
        ),
        ReplayEvent(
            AT + timedelta(minutes=1),
            (quote(at=AT + timedelta(minutes=1)),),
            session_date="2024-01-02",
        ),
    ]
    result = ParityBacktestRunner(rt).run(events, output=tmp_path / "expiry-output")
    assert result["statements"] == []
    assert rt.session.broker.open_orders() == []
    assert rt.session.broker.positions() == []


def test_staggered_bar_intents_expire_and_activate_independently(
    runtime_factory, tmp_path
):
    """先到期的限价单在低价到达前撤销，另一条未来意图按自己的时间成交。"""
    from qrs.deployment.observation.shadow_diff import replay_recorded_shadow

    class StaggeredCore:
        """同一决策包含两个独立有效区间的限价意图。"""

        def on_bar(self, context):
            """冻结一条不可成交限价和一条后续可成交限价。"""
            return [
                OrderIntent(
                    client_order_id="stagger-" + str(number),
                    symbol="A",
                    side="buy",
                    quantity=1,
                    order_type="limit",
                    limit_price=price,
                    effective_at=AT + timedelta(seconds=effective),
                    expires_at=AT + timedelta(seconds=expires),
                )
                for number, (price, effective, expires) in enumerate(
                    [(90, 10, 15), (100, 20, 30)]
                )
            ]

    rt = runtime_factory(StaggeredCore(), name="staggered", symbols={"A": spec()})
    events = [
        ReplayEvent(
            AT,
            (quote(),),
            input_version="frozen",
            available_at=AT,
            decision_id="two-orders",
        ),
        ReplayEvent(
            AT + timedelta(seconds=10), (quote(at=AT + timedelta(seconds=10)),)
        ),
        ReplayEvent(
            AT + timedelta(seconds=15),
            (quote(price=89, at=AT + timedelta(seconds=15)),),
        ),
        ReplayEvent(
            AT + timedelta(seconds=20),
            (quote(at=AT + timedelta(seconds=20)),),
            session_date="2024-01-02",
        ),
    ]
    native = ParityBacktestRunner(rt).run(events, output=tmp_path / "staggered-output")
    assert len(native["statements"]) == 1
    assert rt.session.broker.positions()[0].quantity == 1
    assert [order.state for order in rt.session.broker.order_history()] == [
        "canceled",
        "filled",
    ]
    report = replay_recorded_shadow(rt.store, core_loader=lambda _: StaggeredCore())
    assert report["status"] == "determined"
    assert D(report["total_difference"]) == 0


def test_formal_run_exposes_weight_and_trade_contracts(runtime_factory):
    """正式Run的网页合同保留真实权重、闭仓持有时间和缺失候选身份。"""
    from _stage3_case_helpers import FixtureTargetCore, formal_case

    from qrs.api.queries import QueryService
    from qrs.experiment.definition.index import Registry

    rt = runtime_factory(FixtureTargetCore(), name="canonical-web")
    case = formal_case(
        rt,
        name="canonical-web",
        weights={"A": 1},
        prices=[{"A": 100, "B": 100}, {"A": 105, "B": 100}],
    )
    query = QueryService(rt.session.settings, Registry(rt.session.settings))
    run_id = case["published"]["run_id"]
    trades = query.run_diagnostics(run_id, "trades")
    assert trades["total"] == 1
    assert trades["items"][0]["candidate_id"] is None
    assert trades["items"][0]["holding_hours"] == 30 / 3600
    assert trades["items"][0]["net_pnl"] == 50
    weights = query.run_weights(run_id)
    assert {row["vt_symbol"] for row in weights} == {"A", "B"}
    assert all(row["target_weight"] == 0 for row in weights)
