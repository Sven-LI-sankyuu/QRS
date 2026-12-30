"""只回放匿名标的小时输入，保留源时刻，按本次收件时间触发模拟决策。"""

from datetime import UTC, datetime, timedelta


class Replay:
    """用原生规则的检查点定位下一根，不向规则提供目标或仓位。"""

    def __init__(self, rule):
        """固定短样本，跨进程按原始时间接续。"""
        self.rule = rule

    def poll_inputs(self, now):
        """仅在前笔终结后消费下一根。样本独立于外部行情。"""
        if self.rule.state["pending"]:
            return []
        for i, price in enumerate([100] * 8 + [101, 100, 96, 96, 104, 104]):
            closed = datetime(2026, 12, 8, 16, tzinfo=UTC) + timedelta(hours=i)
            if (self.rule.state["last"] or "") >= closed.isoformat():
                continue
            return [
                dict(
                    event_id=f"hour-{i}",
                    decision=dict(
                        signal_at=closed,
                        available_at=now,
                        input_version=f"hour-{i}",
                        features=dict(
                            symbol="TEST",
                            close=price,
                            opened=(closed - timedelta(hours=1)).isoformat(),
                            closed=closed.isoformat(),
                            interval="1h",
                        ),
                    ),
                )
            ]
        return []


def register(rule):
    """仅用于隔离的协议仿真。"""
    return Replay(rule)
