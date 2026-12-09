"""精度、时间门禁、卖空授权与分阶段资金验收。"""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from _stage3_fixtures import AT, quote, spec
from _stage3_fixtures import runtime_factory as runtime_factory

from qrs.brokers.orders.intent import OrderIntent
from qrs.brokers.risk.limits import check_broker_order
from qrs.strategy.definition.core import (
    ExecutionTimingContract,
    PortfolioView,
    TargetDecision,
)
from qrs.strategy.runtime.intent_translator import translate_targets_to_intents


def timing():
    """收盘信号后一天开盘执行。"""
    return ExecutionTimingContract(
        calendar="XNYS",
        signal_at=AT,
        quote_visible_until=AT,
        effective_at=AT + timedelta(days=1),
        expires_at=AT + timedelta(days=1, hours=7),
    )


def test_decimal_intent():
    """小数数量经过 JSON 与券商映射保持完全一致。"""
    intent = OrderIntent(
        client_order_id="fraction",
        symbol="BTC",
        side="buy",
        quantity="0.00000013",
        order_type="limit",
        limit_price="98765.12345678",
        effective_at=timing().effective_at,
        expires_at=timing().expires_at,
    )
    restored = OrderIntent.model_validate_json(intent.model_dump_json())
    request = restored.to_broker_request(timing().effective_at)
    assert request.quantity == D("0.00000013")
    assert request.limit_price == D("98765.12345678")
    with pytest.raises(ValueError, match="effective_interval"):
        restored.to_broker_request(AT)


def test_sell_first_actual_cash():
    """没有卖出现金时只有减仓单，实际卖出部分后仍等待减仓阶段结束。"""
    target = TargetDecision(weights={"B": 1}, timing=timing())
    quotes = {s: quote(s) for s in ("A", "B")}
    specs = {s: spec(s) for s in quotes}
    p = PortfolioView(equity=1000, cash=0, available_funds=0, quantities={"A": 10})
    plan = translate_targets_to_intents(
        target, p, quotes, specs, decision_id="rebalance"
    )
    assert plan.phase == "reduce" and len(plan.intents) == 1
    assert plan.intents[0].symbol == "A" and plan.intents[0].quantity == 10
    partial = p.model_copy(
        update={"cash": D(400), "available_funds": D(400), "quantities": {"A": D(6)}}
    )
    assert (
        translate_targets_to_intents(
            target,
            partial,
            quotes,
            specs,
            decision_id="rebalance",
            target_quantities=plan.target_quantities,
        ).phase
        == "reduce"
    )
    completed = p.model_copy(
        update={"cash": D(1000), "available_funds": D(1000), "quantities": {}}
    )
    buy = translate_targets_to_intents(
        target,
        completed,
        quotes,
        specs,
        decision_id="rebalance",
        target_quantities=plan.target_quantities,
    )
    assert buy.phase == "increase" and buy.intents[0].quantity == 10


def test_shared_risk(runtime_factory):
    """同一发送路径拒绝未授权卖空和过期报价。"""
    rt = runtime_factory(object())
    for s in rt.symbols:
        rt.session.broker.process_quote(quote(s))
    order = OrderIntent(
        client_order_id="short",
        symbol="A",
        side="sell",
        quantity=1,
        order_type="market",
        effective_at=AT,
        expires_at=AT + timedelta(seconds=10),
    ).to_broker_request(AT)
    limits = rt.session.manifest.risk_limits.model_copy(
        update={"allow_equity_short": False}
    )
    with pytest.raises(ValueError, match="not_authorized"):
        check_broker_order(
            order,
            broker=rt.session.broker,
            snapshot=rt.session.broker.account_snapshot(),
            limits=limits,
            now=AT,
        )
    rt.clock.advance(AT + timedelta(seconds=31))
    with pytest.raises(ValueError, match="stale_quote"):
        rt.session.submit_order(order)
