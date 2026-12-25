"""把 IBKR 五秒实时 Bar 严格聚合为策略使用的一分钟完整 Bar。

聚合器要求一分钟包含十二个互不冲突的五秒切片。启动时遇到的首个残缺分钟只用于
预热。桶内按来源时间排序，预热后的缺口和未授权冲突会阻断交付。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from pydantic import AwareDatetime, Field, model_validator

from qrs.contracts import StrictModel

AGGREGATION_POLICY = "positive_volume_ohlc_v2"


class IbkrFiveSecondBar(StrictModel):
    """表示 IBKR `realtimeBar` 回调的一条标准化事实。"""

    con_id: int = Field(gt=0)
    instrument_id: str = Field(min_length=1)
    started_at: datetime
    received_at: AwareDatetime | None = None
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)
    wap: float = Field(ge=0)
    count: int = Field(ge=0)

    def same_content(self, other: IbkrFiveSecondBar) -> bool:
        """重传到达时间可以不同。保留首次收到该版本的时间，不把重传记作更正。"""
        return self == other.model_copy(update={"received_at": self.received_at})

    @model_validator(mode="after")
    def valid_slice(self) -> IbkrFiveSecondBar:
        """拒绝价格区间矛盾及成交量与笔数不相容的切片。"""
        if (
            not self.low
            <= min(self.open, self.close)
            <= max(self.open, self.close)
            <= self.high
        ):
            raise ValueError("IBKR 五秒开高低收关系无效")
        if (self.volume == 0) != (self.count == 0):
            raise ValueError("IBKR 五秒成交量和成交笔数的零值不一致")
        return self


class CompletedMinuteBar(StrictModel):
    """表示通过连续性检查的一分钟 IBKR 行情。"""

    con_id: int = Field(gt=0)
    instrument_id: str = Field(min_length=1)
    started_at: datetime
    ended_at: datetime
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)
    wap: float = Field(ge=0)
    transactions: int = Field(ge=0)
    source: str = "IBKR realtimeBar 5s"


class IbkrMinuteBarAggregator:
    """按合约独立检查并聚合 IBKR 五秒实时 Bar。"""

    def __init__(
        self,
        on_revision: Callable[[IbkrFiveSecondBar, IbkrFiveSecondBar], None]
        | None = None,
    ) -> None:
        """初始化空合约桶和已完成 Bar 身份。"""
        self._buckets: dict[int, dict[datetime, IbkrFiveSecondBar]] = {}
        self._minute: dict[int, datetime] = {}
        self._initial_partial: set[int] = set()
        self._completed: dict[int, CompletedMinuteBar] = {}
        self._previous_buckets: dict[
            int, tuple[datetime, dict[datetime, IbkrFiveSecondBar]]
        ] = {}
        self.on_revision = on_revision

    @staticmethod
    def _minute_start(timestamp: datetime) -> datetime:
        """返回 UTC 分钟起点并拒绝无时区或非五秒边界。"""
        if timestamp.tzinfo is None:
            raise ValueError("IBKR 五秒 Bar 时刻必须包含时区")
        value = timestamp.astimezone(UTC)
        if value.microsecond or value.second % 5:
            raise ValueError("IBKR 五秒 Bar 没有对齐五秒边界")
        return value.replace(second=0, microsecond=0)

    def _complete(
        self,
        con_id: int,
        minute: datetime | None = None,
        bucket: dict[datetime, IbkrFiveSecondBar] | None = None,
    ) -> CompletedMinuteBar | None:
        """验证当前桶并形成完整分钟，首个启动残缺分钟只丢弃一次。"""
        minute = self._minute[con_id] if minute is None else minute
        bucket = self._buckets[con_id] if bucket is None else bucket
        expected = {minute + timedelta(seconds=value) for value in range(0, 60, 5)}
        if set(bucket) != expected:
            if con_id in self._initial_partial:
                self._initial_partial.remove(con_id)
                return None
            missing = sorted(value.isoformat() for value in expected - set(bucket))
            raise RuntimeError(f"IBKR 一分钟 Bar 存在五秒缺口: {missing}")
        rows = [bucket[timestamp] for timestamp in sorted(bucket)]
        traded_rows = [row for row in rows if row.volume > 0]
        if (
            not traded_rows
            and len(
                {
                    price
                    for row in rows
                    for price in (row.open, row.high, row.low, row.close)
                }
            )
            != 1
        ):
            raise ValueError("IBKR 无成交分钟的来源价格不一致")
        # 十二个切片仍须完整；无成交切片的沿用价不能改变真实成交的价格范围。
        price_rows = traded_rows or rows
        volume = sum(row.volume for row in rows)
        weighted = sum(row.wap * row.volume for row in rows)
        bar = CompletedMinuteBar(
            con_id=con_id,
            instrument_id=rows[0].instrument_id,
            started_at=minute,
            ended_at=minute + timedelta(minutes=1),
            open=price_rows[0].open,
            high=max(row.high for row in price_rows),
            low=min(row.low for row in price_rows),
            close=price_rows[-1].close,
            volume=volume,
            wap=weighted / volume if volume else rows[-1].wap,
            transactions=sum(row.count for row in rows),
        )
        previous = self._completed.get(con_id)
        if (
            previous is not None
            and previous.started_at == minute
            and previous != bar
            and self.on_revision is None
        ):
            raise RuntimeError("相同 IBKR 分钟 Bar 身份出现冲突内容")
        self._completed[con_id] = bar
        return bar

    def add(self, bar: IbkrFiveSecondBar) -> CompletedMinuteBar | None:
        """第十二个不同切片到齐就封存分钟，重复和换桶均不二次交付。"""
        minute = self._minute_start(bar.started_at)
        current = self._minute.get(bar.con_id)
        if current is None:
            self._minute[bar.con_id] = minute
            self._buckets[bar.con_id] = {}
            if bar.started_at.astimezone(UTC).second != 0:
                self._initial_partial.add(bar.con_id)
        elif minute < current:
            previous = self._previous_buckets.get(bar.con_id)
            if (
                self.on_revision is not None
                and previous is not None
                and minute == previous[0]
            ):
                bucket = previous[1]
                old = bucket.get(bar.started_at)
                if old is None:
                    raise RuntimeError("已完成分钟迟到出现未知五秒片段")
                if old.same_content(bar):
                    return None
                self.on_revision(old, bar)
                bucket[bar.started_at] = bar
                completed = self._completed.get(bar.con_id)
                if completed is None or completed.started_at != minute:
                    return None
                return self._complete(bar.con_id, minute, bucket)
            raise RuntimeError("IBKR 五秒 Bar 时间倒退")
        elif minute > current:
            if minute != current + timedelta(minutes=1):
                raise RuntimeError("IBKR 分钟序列存在整分钟缺口")
            if len(self._buckets[bar.con_id]) != 12:
                self._complete(bar.con_id)
            self._previous_buckets[bar.con_id] = (current, self._buckets[bar.con_id])
            self._minute[bar.con_id] = minute
            self._buckets[bar.con_id] = {}
        if self._insert(bar) and len(self._buckets[bar.con_id]) == 12:
            self._initial_partial.discard(bar.con_id)
            return self._complete(bar.con_id)
        return None

    def _insert(self, bar: IbkrFiveSecondBar) -> bool:
        """幂等加入当前分钟，重复身份的冲突内容明确失败。"""
        bucket = self._buckets[bar.con_id]
        key = bar.started_at.astimezone(UTC)
        previous = bucket.get(key)
        if previous is not None:
            if previous.same_content(bar):
                return False
            if self.on_revision is None:
                raise RuntimeError("相同 IBKR 五秒 Bar 身份出现冲突内容")
            self.on_revision(previous, bar)
        bucket[key] = bar
        return True

    def reset(self, con_id: int) -> None:
        """网络缺口后重新等待完整分钟，历史补齐由调用方负责。"""
        self._buckets.pop(con_id, None)
        self._minute.pop(con_id, None)
        self._previous_buckets.pop(con_id, None)
        self._completed.pop(con_id, None)
        self._initial_partial.discard(con_id)

    def components(self, bar: CompletedMinuteBar) -> list[IbkrFiveSecondBar]:
        """返回刚完成或修订分钟的十二条来源切片，用于持久化重放证据。"""
        minute = self._minute[bar.con_id]
        bucket = self._buckets[bar.con_id]
        if minute != bar.started_at:
            minute, bucket = self._previous_buckets[bar.con_id]
        if minute != bar.started_at or len(bucket) != 12:
            raise RuntimeError("完成分钟缺少对应来源切片")
        return [bucket[key] for key in sorted(bucket)]
