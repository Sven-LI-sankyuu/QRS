"""统一账户、风控与回放的事件时钟；模拟时间只允许向前推进。"""

from datetime import UTC, datetime
from typing import Protocol


def aware(moment: datetime) -> datetime:
    """验证时区并规范到 UTC。"""
    if moment.utcoffset() is None:
        raise ValueError("事件时间必须包含时区")
    return moment.astimezone(UTC)


class Clock(Protocol):
    """提供当前可见事件时刻。"""

    def now(self) -> datetime:
        """返回带时区时刻。"""
        ...


class SystemClock:
    """使用真实 UTC 时钟。"""

    def now(self) -> datetime:
        """读取系统时间。"""
        return datetime.now(UTC)


class SimulationClock:
    """由冻结事件驱动且禁止倒退的时钟。"""

    def __init__(self, moment: datetime):
        """建立回放起点。"""
        self.moment = aware(moment)

    def now(self) -> datetime:
        """读取回放时刻。"""
        return self.moment

    def advance(self, moment: datetime) -> None:
        """推进到下一事件，拒绝倒序。"""
        moment = aware(moment)
        if moment < self.moment:
            raise ValueError("模拟时钟不能倒退")
        self.moment = moment
