"""共享确定性样本；供各层测试独立导入。"""

from qrs.brokers.contracts import BrokerOrderRequest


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
