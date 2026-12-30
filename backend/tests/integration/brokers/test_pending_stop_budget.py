"""独立样本核对买入止损的价格上界、部分成交剩余量和三种资金约束。"""

from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from support.replay_fixtures import AT, quote, spec

from qrs.brokers.contracts import (
    BrokerAccountSnapshot,
    BrokerCapabilities,
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerPosition,
    QuoteUnavailable,
)
from qrs.brokers.risk.limits import AccountRiskLimits, check_broker_order


class PendingStopBroker:
    """现价100，原买入单五股触发价150，其中两股已经成交。"""

    def capabilities(self):
        """显式支持止损。"""
        return BrokerCapabilities(order_types=("market", "limit", "stop"))

    def symbol_spec(self, symbol):
        """整数股票合约。"""
        return spec(symbol)

    def latest_quote(self, symbol):
        """当前真实双边价100。"""
        return quote(symbol)

    def positions(self):
        """已成交两股单独进入实际仓位。"""
        return [
            BrokerPosition(position_id="A", symbol="A", quantity=2, average_price=150)
        ]

    def open_orders(self):
        """仅剩三股应按450预留。"""
        return [
            BrokerOrderStatus(
                order_id="first",
                request=BrokerOrderRequest(
                    client_order_id="first",
                    symbol="A",
                    side="buy",
                    quantity=5,
                    order_type="stop",
                    stop_price=150,
                ),
                state="partially_filled",
                filled_quantity=2,
            )
        ]


@pytest.mark.parametrize(
    "environment,age,qty,mode,expected",
    [
        ("paper", 1, 183, "stale", "mark"),
        ("paper", 1, 183, "absent", "mark"),
        ("paper", 1, 183, "recover", "quote"),
        ("paper", 1, 184, "stale", "invalid_reduce_only_position"),
        ("paper", 11, 183, "stale", "stale_quote"),
        ("paper", 1, 183, "unauthorized", "stale_quote"),
        ("paper", 1, 183, "expired", "stale_quote"),
        ("live", 1, 183, "stale", "stale_quote"),
        ("paper", 1, 0, "stale", "stale_quote"),
    ],
)
def test_fill_then_quote_expires(environment, age, qty, mode, expected):
    """部分成交后同票改量。估值不能掩盖超卖、过期持仓、实盘或买入的报价缺口。"""
    original = BrokerOrderRequest(
        client_order_id="first",
        symbol="A",
        side="sell",
        quantity=100,
        order_type="stop",
        reduce_only=True,
        stop_price=98,
        time_in_force="gtc",
    )
    action = (
        original.model_copy(
            update=dict(
                quantity=D(qty), client_order_id="next", replaces_order_id="stop"
            )
        )
        if qty
        else BrokerOrderRequest(
            symbol="A",
            client_order_id="buy",
            side="buy",
            quantity=1,
            order_type="market",
        )
    )
    old = quote(at=AT - timedelta(seconds=11))
    prices = [old, old, old]
    if mode == "recover":
        prices[1] = quote()
    if mode == "absent":
        prices = [QuoteUnavailable("A", "missing") for _ in range(3)]
    broker = SimpleNamespace(
        adapter_id="ibkr",
        config=SimpleNamespace(environment=environment),
        symbol_spec=spec,
        latest_quote=Mock(side_effect=prices),
        capabilities=lambda: BrokerCapabilities(
            order_types=("market", "stop"), order_modification=True
        ),
        positions=lambda: [
            BrokerPosition(
                position_id="A",
                symbol="A",
                quantity=183,
                average_price=100,
                market_price=99,
                market_value=18117,
                valuation_at=AT - timedelta(seconds=age),
                valuation_currency="USD",
            )
        ],
        open_orders=lambda: [
            BrokerOrderStatus(order_id="stop", request=original, state="open")
        ],
    )
    args = dict(
        broker=broker,
        now=AT,
        snapshot=BrokerAccountSnapshot(
            account_id="fixture",
            currency="USD",
            cash=80000,
            equity=100000,
            available_funds=80000,
            observed_at=AT,
        ),
        limits=AccountRiskLimits(
            max_quote_age_seconds=10,
            paper_stop_mark_window=None
            if mode == "unauthorized"
            else (
                AT - timedelta(minutes=1),
                AT if mode == "expired" else AT + timedelta(minutes=1),
            ),
            max_order_notional=25000,
            max_order_equity_fraction=0.3,
        ),
    )
    if expected in {"mark", "quote"}:
        receipt = check_broker_order(action, **args)
        assert receipt["accepted"] and ("protective_valuation" in receipt) == (
            expected == "mark"
        )
        assert D(receipt["risk_price"]) == (99 if expected == "mark" else 100)
    else:
        with pytest.raises(ValueError, match=expected):
            check_broker_order(action, **args)
    assert broker.latest_quote.call_count == (
        1 if environment == "live" or not qty else 2 if mode == "recover" else 3
    )


@pytest.mark.parametrize(
    "constraint,quantity", [("cash", 4), ("allocation", 3), ("daily", 3)]
)
def test_stop_budget_uses_trigger_and_remaining(constraint, quantity):
    """按止损价预留后，现金、配置和日内额度分别拒绝超限请求。"""
    limits = dict(
        max_order_notional=10000,
        max_gross_exposure_fraction=10,
        max_net_exposure_fraction=10,
    )
    if constraint == "allocation":
        limits["max_allocated_gross_fraction"] = 0.9
    elif constraint == "daily":
        limits["max_daily_buy_equity_fraction"] = 0.9
    snapshot = BrokerAccountSnapshot(
        account_id="fixture",
        currency="USD",
        cash=800,
        equity=1000,
        available_funds=800,
        observed_at=AT,
    )
    request = BrokerOrderRequest(
        client_order_id="second",
        symbol="A",
        side="buy",
        quantity=quantity,
        order_type="market",
    )
    expected = {
        "cash": "insufficient_available_funds_or_margin",
        "allocation": "max_allocated_gross_fraction",
        "daily": "max_daily_buy_equity_fraction",
    }[constraint]
    with pytest.raises(ValueError, match=expected):
        check_broker_order(
            request,
            broker=PendingStopBroker(),
            snapshot=snapshot,
            limits=AccountRiskLimits(**limits),
            now=AT,
            daily_buy_notional=D(300),
        )


def test_partial_fill_is_not_reserved_twice():
    """两股实际仓位加三股剩余量；750资金需求仍低于800现金。"""
    snapshot = BrokerAccountSnapshot(
        account_id="fixture",
        currency="USD",
        cash=800,
        equity=1000,
        available_funds=800,
        observed_at=AT,
    )
    request = BrokerOrderRequest(
        client_order_id="second",
        symbol="A",
        side="buy",
        quantity=3,
        order_type="market",
    )
    check_broker_order(
        request,
        broker=PendingStopBroker(),
        snapshot=snapshot,
        limits=AccountRiskLimits(
            max_order_notional=10000,
            max_gross_exposure_fraction=10,
            max_net_exposure_fraction=10,
        ),
        now=AT,
    )


def test_original_stop_budget_rejects_combined_1250():
    """两股已成交的三股余额预留450，加上新买八股800超过可用1000。"""
    snapshot = BrokerAccountSnapshot(
        account_id="fixture",
        currency="USD",
        cash=1000,
        equity=1000,
        available_funds=1000,
        observed_at=AT,
    )
    request = BrokerOrderRequest(
        client_order_id="second",
        symbol="A",
        side="buy",
        quantity=8,
        order_type="market",
    )
    with pytest.raises(ValueError, match="insufficient_available_funds_or_margin"):
        check_broker_order(
            request,
            broker=PendingStopBroker(),
            snapshot=snapshot,
            limits=AccountRiskLimits(
                max_order_notional=10000,
                max_net_exposure_fraction=10,
                max_gross_exposure_fraction=10,
            ),
            now=AT,
        )
