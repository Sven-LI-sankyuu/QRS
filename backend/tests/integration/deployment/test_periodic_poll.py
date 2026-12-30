"""空轮询只承担一次到期巡查。确认账户、原票、逐笔、时钟与动作不跨用途复用。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest

from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

NOW = datetime(2026, 3, 10, 14, 30, 10, tzinfo=UTC)


class Paper:
    """同一轮返回完整账户，证明只准消费一次。"""

    def __init__(self):
        """基线保留两币种及已结束委托。"""
        self.proof = dict(
            account=True,
            positions=True,
            orders=True,
            completed_orders=True,
            executions=True,
            currencies=["HKD", "USD"],
            request=3,
            generation=4,
            started_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=NOW.isoformat(),
        )
        self.batch = Row(cash_by_currency={"HKD": 1, "USD": 50}), [], []
        self.local = False

    def capabilities(self):
        """局部持仓无权覆盖全户巡查。"""
        return Row(positions_scoped=self.local)

    def take_observation_proof(self, batch):
        """更换批次或已消费一律没有证明。"""
        if batch is not self.batch:
            return None
        proof, self.proof = self.proof, None
        return proof


def test_periodic_account_requires_full_new_poll():
    """已到期、没有下单或策略判断的本次查询可独立承担一次巡查。"""
    broker = Paper()
    session = Row(broker=broker, clock=Row(now=lambda: NOW), _record_observation=Mock())
    for i in range(2):
        proof = BrokerDeploymentSession.record_ordinary(
            session, broker.batch, scheduled=NOW - timedelta(seconds=2)
        )
        assert bool(proof) == (i == 0)
    session._record_observation.assert_called_once_with(
        *broker.batch,
        scoped=False,
        full_inventory=False,
        statement_start=None,
        statement_end=None,
    )


@pytest.mark.parametrize(
    "problem",
    [
        "local",
        "not_due",
        "late",
        "order",
        "account",
        "positions",
        "orders",
        "executions",
        "completed_orders",
        "currencies",
        "wrong_batch",
        "reversed",
    ],
)
def test_periodic_account_rejects_scope_or_time_gap(problem):
    """失去任一范围或时间证据，就不能用本次读取核销巡查。"""
    broker = Paper()
    session = Row(broker=broker, clock=Row(now=lambda: NOW), _record_observation=Mock())
    due = NOW - timedelta(seconds=2)
    batch = broker.batch
    if problem == "local":
        broker.local = True
    elif problem == "not_due":
        due = NOW
    elif problem == "late":
        broker.proof["completed_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif problem == "order":
        batch[2].append(object())
    elif problem == "wrong_batch":
        batch = tuple(list(batch))
    elif problem == "currencies":
        broker.proof[problem] = ["USD"]
    elif problem == "reversed":
        broker.proof["completed_at"] = due.isoformat()
    else:
        broker.proof[problem] = False
    result = BrokerDeploymentSession.record_ordinary(session, batch, scheduled=due)
    assert result is None and not session._record_observation.called
