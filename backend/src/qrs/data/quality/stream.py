"""记录单条行情流的有效水位与故障区间。策略按自己的时效要求消费状态变化。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

StreamState = Literal[
    "waiting", "live", "stale", "invalid", "unavailable", "disconnected"
]


@dataclass(slots=True)
class StreamHealth:
    """一代订阅的状态。最后有效数据时间与故障开始时间分别保留。"""

    since: datetime
    state: StreamState = "waiting"
    last_valid_at: datetime | None = None
    reason: str | None = None
    incidents: int = 0
    outage_since: datetime | None = None

    def change(
        self, state: StreamState, now: datetime, reason: str | None = None
    ) -> dict | None:
        """仅发布状态或原因变化，同一次故障的持续时间跨错误类别累计。"""
        if (state, reason) == (self.state, self.reason):
            return None
        previous = self.state
        if state != "live" and self.outage_since is None:
            self.outage_since = self.since if previous == "waiting" else now
            self.incidents += 1
        self.state, self.reason, self.since = state, reason, now
        event = {**self.snapshot(now), "previous": previous}
        if state == "live":
            self.outage_since = None
        return event

    def observe(
        self, market_at: datetime, now: datetime, max_age: timedelta | None
    ) -> dict | None:
        """旧数据只推进真实水位；仍超出调用方时限时保持延迟状态。"""
        if market_at > now or (
            self.last_valid_at is not None and market_at < self.last_valid_at
        ):
            return None
        self.last_valid_at = market_at
        if max_age is not None and now - market_at > max_age:
            return self.change("stale", now, "age_limit")
        return self.change("live", now)

    def check_age(self, now: datetime, limit: timedelta) -> dict | None:
        """按消费方给定时限检查首报和静默，故障不会被时效检查覆盖。"""
        if (
            self.state in {"waiting", "live"}
            and now - (self.last_valid_at or self.since) > limit
        ):
            return self.change("stale", now, "age_limit")
        return None

    def snapshot(self, now: datetime) -> dict:
        """提供可序列化水位，外部可按各自时钟计算等待、停开仓或退出条件。"""
        return {
            "state": self.state,
            "severity": {
                "waiting": "info",
                "live": "info",
                "stale": "warning",
                "invalid": "warning",
                "unavailable": "error",
                "disconnected": "error",
            }[self.state],
            "reason": self.reason,
            "since": self.since.isoformat(),
            "at": now.isoformat(),
            "incidents": self.incidents,
            "last_valid_at": self.last_valid_at.isoformat()
            if self.last_valid_at
            else None,
            "age_seconds": (now - self.last_valid_at).total_seconds()
            if self.last_valid_at
            else None,
            "outage_since": self.outage_since.isoformat()
            if self.outage_since
            else None,
            "outage_seconds": (now - self.outage_since).total_seconds()
            if self.outage_since
            else 0,
        }
