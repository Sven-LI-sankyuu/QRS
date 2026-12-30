"""为原有多因子模板提供两段独立行情，重启后只给下一根收盘。"""

from datetime import UTC, datetime, timedelta


class Quotes:
    """固定行情分段，不读取目标、持仓或成交。"""

    def __init__(self, rule):
        """按检查点选择尚未交付的一段。"""
        self.initial = rule.last_at
        self.done = False

    def poll_inputs(self, now):
        """五个相邻交易日，首段四根，恢复后一根。"""
        if self.done:
            return
        self.done = True
        for i, price in enumerate([94, 97, 95, 100, 90]):
            if bool(self.initial) != (i == 4):
                continue
            at = datetime(2026, 12, 7, 21, tzinfo=UTC) + timedelta(days=i)
            bar = dict(open=price, high=price, low=price, close=price, volume=1000)
            yield dict(
                event_id=f"rank-{i}",
                decision=dict(
                    signal_at=at,
                    available_at=at,
                    input_version=f"rank-{i}",
                    features={"bars": {"TEST": bar}},
                ),
            )


def register(rule):
    """正式部署插件登记入口。"""
    return Quotes(rule)
