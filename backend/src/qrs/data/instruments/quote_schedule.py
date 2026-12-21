"""为有限行情名额选择下一轮观察集合，兼顾阈值触及风险与全池巡查。

调用方负责注册候选、标记持仓和委托、提供同单位的阈值距离与波动。
调度器分别记录成功观测和订阅尝试；调用方在订阅成功后提交名单。
"""

from collections.abc import KeysView, Mapping, Set
from dataclasses import dataclass
from math import erfc, inf, isfinite, log, sqrt

from pydantic import BaseModel, ConfigDict, Field, model_validator


class QuoteCapacityExceeded(ValueError):
    """当前实际持仓和订单的保护需求超过报价名额。"""


@dataclass(frozen=True, slots=True)
class ThresholdObservation:
    """一次真实观测，波动率单位为信号单位除以平方根秒。"""

    distance: float
    volatility: float
    observed_at: float

    def normalized_distance(self, now: float, horizon: float) -> float:
        """以期间波动为单位度量距离，用于比较极小概率，避免概率下溢导致同分。"""
        if (
            not isfinite(self.distance)
            or not isfinite(self.volatility)
            or self.volatility <= 0
            or not isfinite(self.observed_at)
            or self.observed_at > now
            or not isfinite(now)
            or not isfinite(horizon)
            or horizon <= 0
        ):
            raise ValueError("阈值距离、波动、观测时间或预测周期无效")
        return (
            abs(self.distance)
            / self.volatility
            / sqrt(now - self.observed_at + horizon)
        )

    def touch_probability(self, now: float, horizon: float) -> float:
        """估计从上次观测至下一轮结束触及固定边界的概率。"""
        return erfc(self.normalized_distance(now, horizon) / sqrt(2))


def select_quotes(
    attempts: Mapping[str, float | None],
    observations: Mapping[str, ThresholdObservation],
    *,
    protected: Set[str],
    current: Set[str],
    slots: int,
    exploration: int,
    now: float,
    horizon: float,
    first_sweep: int | None = None,
    retention: float = 1.0,
) -> tuple[str, ...]:
    """先保留保护席与最久未尝试的席位，再按触及概率填满本轮名额。"""
    if not (
        slots >= 1
        and 1 <= exploration <= slots
        and (first_sweep is None or 1 <= first_sweep <= slots)
        and isfinite(retention)
        and retention >= 1
        and isfinite(now)
        and isfinite(horizon)
        and horizon > 0
    ):
        raise ValueError("名额、巡查席数或周期无效")
    if not protected <= attempts.keys() or len(protected) > slots:
        raise ValueError("保护集合缺少标的或超出容量")
    if len(protected) == slots and len(attempts) > slots:
        raise ValueError("保护标的占满名额，无法轮巡剩余候选")
    if observations.keys() - attempts.keys():
        raise ValueError("观测含有候选池以外的标的")
    if any(t is not None and (not isfinite(t) or t > now) for t in attempts.values()):
        raise ValueError("尝试时间无效")
    scores = {
        k: value.normalized_distance(now, horizon) / (retention if k in current else 1)
        for k, value in observations.items()
    }
    remaining = slots - len(protected)
    oldest_first = sorted(
        attempts.items(),
        key=lambda item: (-inf if item[1] is None else item[1], item[0]),
    )
    eligible = [symbol for symbol, _ in oldest_first if symbol not in protected]
    if first_sweep is not None and any(attempts[k] is None for k in eligible):
        exploration = first_sweep
    fair_count = min(exploration, remaining, len(eligible))
    ranked = sorted(
        eligible[fair_count:], key=lambda k: (scores.get(k, inf), k not in current, k)
    )
    return (
        tuple(sorted(protected))
        + tuple(eligible[:fair_count])
        + tuple(ranked[: remaining - fair_count])
    )


class QuoteRotationConfig(BaseModel):
    """冻结报价名额、连续池保底席、首遍和稳态巡查席，以及最短观察周期。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    slots: int = Field(ge=1)
    core_quotes: int = Field(default=0, ge=0)
    exploration: int = Field(ge=1)
    first_sweep: int | None = Field(default=None, ge=1)
    retention: float = Field(default=1, ge=1)
    interval_seconds: float = Field(default=60, gt=0)

    @model_validator(mode="after")
    def valid_counts(self) -> "QuoteRotationConfig":
        """在连接前拒绝放不下的预算。"""
        if max(self.core_quotes, self.exploration, self.first_sweep or 0) > self.slots:
            raise ValueError("报价保护或巡查席超过报价总数")
        return self


class QuoteRotation:
    """保存一条连接的尝试记录与有效价格，只有执行成功才提交新名单。"""

    def __init__(self, config: QuoteRotationConfig) -> None:
        """从空集合启动，重新连接时重新确认每只标的。"""
        self.config = config
        self.active_since: dict[str, float] = {}
        self.attempts: dict[str, float] = {}
        self.marks: dict[str, tuple[float, float]] = {}

    @property
    def current(self) -> KeysView[str]:
        """当前连接上已提交的报价名称。"""
        return self.active_since.keys()

    def observe(self, key: str, price: float, observed_at: float) -> bool:
        """保存最新有效价格与真实观测时刻，过期的异序数据不回拨水位。"""
        if not (isfinite(price) and price > 0 and isfinite(observed_at)):
            raise ValueError("报价中点或观测时间无效")
        if key not in self.current or observed_at < self.active_since[key]:
            return False
        if key in self.marks and observed_at < self.marks[key][1]:
            return False
        self.marks[key] = price, observed_at
        return True

    def plan(
        self,
        targets: Mapping[str, tuple[float, float] | None],
        *,
        bars: Set[str],
        protected: Set[str],
        now: float,
    ) -> tuple[str, ...]:
        """按输入顺序分核心报价，核心已有连续分钟，剩余报价专供外围巡查。"""
        cfg = self.config
        if not isfinite(now):
            raise ValueError("轮次时间无效")
        if not protected <= targets.keys():
            raise ValueError("保护标的缺少报价身份")
        if len(protected) > cfg.slots:
            raise QuoteCapacityExceeded(
                f"保护标的 {len(protected)} 只，报价名额 {cfg.slots} 个"
            )
        fixed = set(protected)
        for key in targets:
            if len(fixed) >= cfg.core_quotes:
                break
            if key in bars:
                fixed.add(key)
        if len(fixed) == cfg.slots:
            return tuple(sorted(fixed))
        attempts = {
            k: self.attempts.get(k) for k in targets if k in fixed or k not in bars
        }
        observations = {}
        for key in attempts:
            target = targets[key]
            if target is None:
                continue
            boundary, sigma = target
            if not (
                isfinite(boundary) and boundary > 0 and isfinite(sigma) and sigma > 0
            ):
                raise ValueError(f"标的 {key} 的价格阈值或波动无效")
            if key in self.marks:
                price, stamp = self.marks[key]
                observations[key] = ThresholdObservation(
                    log(price) - log(boundary), sigma, stamp
                )
        return select_quotes(
            attempts,
            observations,
            protected=fixed,
            current=self.current,
            slots=cfg.slots,
            exploration=cfg.exploration,
            now=now,
            horizon=cfg.interval_seconds,
            first_sweep=cfg.first_sweep,
            retention=cfg.retention,
        )

    def applied(
        self, selected: tuple[str, ...], universe: Set[str], now: float
    ) -> None:
        """订阅成功后推进尝试时钟，移除离池标的以限制长期内存。"""
        keys = set(selected)
        if not (
            isfinite(now)
            and len(keys) == len(selected) <= self.config.slots
            and keys <= universe
        ):
            raise ValueError("已执行报价名单或尝试时间无效")
        self.active_since = {k: self.active_since.get(k, now) for k in selected}
        self.attempts = {k: v for k, v in self.attempts.items() if k in universe}
        self.attempts.update(dict.fromkeys(selected, now))
        self.marks = {k: v for k, v in self.marks.items() if k in universe}

    def reconcile(self, sent: Mapping[str, float], universe: Set[str]) -> None:
        """按真实请求开始时刻登记局部差额，同代留席不推进尝试时钟。"""
        if len(sent) > self.config.slots or not sent.keys() <= universe:
            raise ValueError("实际报价请求越出范围或容量")
        for key, stamp in sent.items():
            if not isfinite(stamp):
                raise ValueError("订阅时间无效")
            if self.active_since.get(key) != stamp:
                self.attempts[key] = stamp
        self.active_since = dict(sent)
