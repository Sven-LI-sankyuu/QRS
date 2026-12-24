"""部署交接只核验业务基线和在途责任，账户独占及主机交接归券商层。"""

from qrs.brokers.accounts.ownership import transfer


def settled(session, db):
    """核对券商未结委托与本地未知提交，不改变账户状态。"""
    start = session.registry.get(session.manifest.deployment_id).baseline_at
    if session.manifest.observation.statement_start is not None:
        declared = session.manifest.observation.statement_start
        if declared < start:
            raise ValueError("流水读取起点不能早于账户期初")
        start = declared
    end = session.clock.now()
    if end < start:
        raise ValueError("当前账户时钟早于期初")
    if end == start:
        session.observe()
    else:
        session.observe(statement_start=start, statement_end=end)
    if (
        session.broker.open_orders()
        or db.execute(
            "SELECT 1 FROM broker_submissions WHERE result IS NULL LIMIT 1"
        ).fetchone()
        or db.execute(
            "SELECT 1 FROM broker_cancellations WHERE result IS NULL LIMIT 1"
        ).fetchone()
    ):
        raise ValueError("账户有在途订单或未知提交，须先对账")


def change_owner(session, action, ticket, *, recipient=None):
    """核对整个业务期间再交接发送者。"""
    return transfer(session, action, ticket, verify=settled, recipient=recipient)
