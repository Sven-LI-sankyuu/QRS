"""独立验算外部资金流、时间加权收益以及缺少估值时的金额损益。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from qrs.brokers.accounts.returns import (
    AccountReturnPeriod,
    ExternalFlowValuation,
    account_return_path,
)


def calculate(opening, closing, events, *, total=None):
    """以同一个账户日创建可追溯的资金和估值证据。"""
    start = datetime(2025, 3, 3, tzinfo=UTC)
    end = start + timedelta(days=1)
    flows = tuple(
        ExternalFlowValuation(
            str(i),
            start + timedelta(hours=i + 1),
            Decimal(after - before),
            Decimal(before),
            Decimal(after),
            "JPY",
        )
        for i, (before, after) in enumerate(events)
    )
    period = AccountReturnPeriod(
        start,
        end,
        Decimal(opening),
        Decimal(closing),
        None,
        Decimal(total) if total is not None else sum(event.amount for event in flows),
        end,
        "JPY",
        "test-statement",
        True,
        flows,
    )
    points = [
        dict(at=start.isoformat(), equity=opening),
        dict(at=end.isoformat(), equity=closing),
    ]
    return period, account_return_path(points, [period], start, "JPY", end)


@pytest.mark.parametrize(
    "opening, closing, events, amount, percent",
    [
        (1000000, 1500000, [(1000000, 1500000)], 0, 0),
        (1000000, 2420000, [(1100000, 2200000)], 320000, 21),
        (100, 99, [(100, 200), (180, 80)], -1, 11.375),
    ],
)
def test_time_weighted_flow_boundaries(opening, closing, events, amount, percent):
    """逐笔按前后估值连乘，抵消的存取仍会改变收益基数。"""
    _, result = calculate(opening, closing, events)
    assert result["pnl"] == amount
    assert result["change_percent"] == pytest.approx(percent)
    assert result["return_verified"]


def test_amount_survives_missing_boundary_and_future_receipt():
    """同币种外部资金总额足以核实损益金额，百分比仍需要完整边界。"""
    period, result = calculate(1000000, 2420000, [], total=1100000)
    assert result["pnl"] == 320000 and result["change_percent"] is None
    assert result["pnl_as_of"] == period.end_at.isoformat()
    points = [
        dict(at=period.start_at.isoformat(), equity=1000000),
        dict(at=period.end_at.isoformat(), equity=2420000),
    ]
    late = replace(period, observed_at=period.end_at + timedelta(days=1))
    assert (
        account_return_path(points, [late], period.start_at, "JPY", period.end_at)[
            "pnl"
        ]
        is None
    )


def test_flow_identity_currency_and_order_are_verified():
    """来源重复、错币或迟于该期间的估值均须拒绝。"""
    p, _ = calculate(100, 150, [(100, 150)])
    f = p.flow_valuations[0]
    for invalid in [
        (f, f),
        (replace(f, currency="USD"),),
        (replace(f, at=p.end_at + timedelta(seconds=1)),),
    ]:
        with pytest.raises(ValueError):
            replace(p, flow_valuations=invalid)
