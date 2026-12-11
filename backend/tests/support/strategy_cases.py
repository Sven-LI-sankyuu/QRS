"""共享确定性样本；供各层测试独立导入。"""

from datetime import timedelta

from qrs.brokers.orders.intent import OrderIntent
from qrs.strategy.definition.core import ExecutionTimingContract
from support.replay_fixtures import AT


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
