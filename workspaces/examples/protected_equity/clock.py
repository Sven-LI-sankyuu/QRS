"""纸盘分钟观察入口。只推进当前时刻，持仓变化由同一匿名规则消费。"""


class Clock:
    """不保存交易状态。进程重启后的已消费时点由账户识别。"""

    def __init__(self, rule):
        """采用规则和账户共同核实过的冻结窗口。"""
        if not rule.params.window:
            raise ValueError("缺少分钟演练窗口")
        self.window = rule.params.window
        self.rule = rule
        self.last = None
        self.last_residual = None

    def poll_inputs(self, now):
        """正常决策按分钟。止损后的迟到余仓每两秒单独核查，禁止补发错过的输入。"""
        if not self.window[0] <= now < self.window[3]:
            return []
        minute = int(now.timestamp()) // 60
        if (
            self.last == minute
            and self.rule.data["done"]
            and self.rule.data["filled"] > 0
        ):
            slot = int(now.timestamp()) // 2
            if slot != self.last_residual:
                self.last_residual = slot
                return [
                    dict(
                        event_id=f"residual-{slot}",
                        decision=dict(
                            available_at=now, features={"signal": "residual"}
                        ),
                    )
                ]
        if self.last == minute:
            return []
        self.last = minute
        self.last_residual = int(now.timestamp()) // 2
        return [
            dict(
                event_id=f"sample-{minute}",
                decision=dict(available_at=now, features={"signal": "step"}),
            )
        ]


def register(rule):
    """同一时钟可接受实际时间和本地撮合显式时间。"""
    return Clock(rule)
