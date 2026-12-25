"""共享确定性样本；供各层测试独立导入。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from qrs.brokers.orders.instructions import (
    TradingIntentSide,
    TradingOrderType,
    create_trading_intent,
)
from qrs.brokers.risk.budgets import BrokerTradingRiskLimits


def _limits(*, fractional: bool = False) -> BrokerTradingRiskLimits:
    """返回测试使用的冻结小额风险限制。"""
    return BrokerTradingRiskLimits(
        allocated_capital=100,
        max_order_notional=5,
        max_daily_buy_notional=10,
        max_total_strategy_market_value=10,
        max_quote_age_seconds=10,
        allow_fractional_shares=fractional,
        minimum_quantity_increment=0.001 if fractional else 1,
    )


def _intent(
    *,
    quantity: float = 1,
    side: TradingIntentSide = TradingIntentSide.BUY,
    event_id: str = "bar-1",
) -> Any:
    """构建稳定身份的限价订单意图。"""
    now = datetime(2026, 10, 21, tzinfo=UTC)
    return create_trading_intent(
        run_id="paper-test-run",
        strategy_id="test_strategy",
        decision_event_id=event_id,
        sequence=0,
        purpose="entry" if side is TradingIntentSide.BUY else "exit",
        instrument_id="AAA.SMART",
        con_id=1001,
        side=side,
        order_type=TradingOrderType.LIMIT,
        quantity=quantity,
        limit_price=4,
        decision_at=now,
        effective_at=now,
        expires_at=now + timedelta(minutes=1),
        reason="test",
    )
