"""提供具体月份期货的正式只读策略适配器。

观察器记录来源、月份、完整分钟和研究序列映射，使用冻结交易日历判断市场时段。
它始终返回空订单意图；月份轮换只改变观察映射，已有仓位和订单仍由账户运行器订阅。
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pandas as pd
from pydantic import Field

from qrs.contracts import StrictModel
from qrs.data.assets.market_history import market_history_bars
from qrs.data.instruments.futures_schedule import FuturesContractSchedule
from qrs.data.instruments.market_data_contracts import MarketMinute
from qrs.data.instruments.subscription import InstrumentSubscription
from qrs.strategy.definition.events import StrategyRuntimeEvent


class FuturesObserverParameters(StrictModel):
    """冻结分钟观察范围；具体月份来自运行器合约映射。"""

    history_minutes: int = Field(
        default=60,
        ge=1,
        le=10080,
        description="启动时按原始月份回补的历史分钟范围，单位为分钟。",
    )
    maximum_observed_minutes: int = Field(
        default=1440,
        ge=1,
        le=10080,
        description="内存保留完整分钟数量上限，单位为分钟。",
    )


class FuturesContractObserver:
    """记录期货月份事实并禁止产生执行意图。"""

    def __init__(
        self,
        instruments: list[InstrumentSubscription],
        calendar: str = "CMES",
        parameters: FuturesObserverParameters | None = None,
        timezone: str = "America/Chicago",
    ) -> None:
        """核对合约月份和显式日历，不执行网络请求。"""
        if not instruments or any(row.sec_type != "FUT" for row in instruments):
            raise ValueError("期货观察器要求已核验的具体月份合约")
        if len({row.instrument_id for row in instruments}) != len(instruments):
            raise ValueError("期货观察合约身份重复")
        self.instruments = list(instruments)
        self.active_con_ids: dict[str, int] = {}
        for row in sorted(instruments, key=lambda item: cast(str, item.contract_month)):
            if row.research_series_id is None:
                raise ValueError("期货月份缺少研究序列映射")
            self.active_con_ids.setdefault(row.research_series_id, row.con_id)
        self.calendar = FuturesContractSchedule(instruments, calendar, timezone)
        self.parameters = parameters or FuturesObserverParameters()
        self.tables: dict[str, Any] = {}
        self.market_covered_until = pd.Timestamp(
            datetime.now(UTC) - timedelta(minutes=self.parameters.history_minutes)
        ).floor("min")
        self.minutes: list[dict[str, Any]] = []
        self.last_minute: pd.Timestamp | None = None
        self.last_event_at: str | None = None
        self.event_count = 0
        self.phase = "observing"

    def subscriptions(self) -> list[InstrumentSubscription]:
        """返回各月份的独立订阅身份。"""
        return [
            row
            for row in self.instruments
            if row.con_id in self.active_con_ids.values()
        ]

    def on_event(self, event: StrategyRuntimeEvent) -> None:
        """消费已完成分钟和恢复事件，只保存观察结果。"""
        if event.kind == "contract_roll":
            roll = event.payload
            if (
                self.active_con_ids.get(roll["research_series_id"])
                != roll["old_con_id"]
            ):
                raise ValueError("换月旧合约与当前研究映射不同")
            if roll["new_con_id"] not in {row.con_id for row in self.instruments}:
                raise ValueError("换月新合约尚未核验")
            if datetime.fromisoformat(roll["effective_at"]) > event.observed_at:
                raise ValueError("换月生效时刻尚未到达")
            self.active_con_ids[roll["research_series_id"]] = roll["new_con_id"]
        if event.kind in {"completed_bar", "market_recovery"}:
            known = {row.instrument_id for row in self.instruments}
            for raw in market_history_bars(event.payload):
                bar = MarketMinute.model_validate(raw)
                if bar.instrument_id not in known or bar.provider != "ibkr":
                    raise ValueError("期货观察收到未知月份或不同来源")
                existing = next(
                    (
                        row
                        for row in self.minutes
                        if row["instrument_id"] == bar.instrument_id
                        and row["started_at"] == bar.started_at.isoformat()
                    ),
                    None,
                )
                facts = bar.model_dump(mode="json", exclude={"received_at", "revision"})
                if existing is not None and existing != facts:
                    raise ValueError("已观察期货分钟发生修订，必须核对")
                if existing is None:
                    self.minutes.append(facts)
                if self.last_minute is None or bar.ended_at > self.last_minute:
                    self.last_minute = pd.Timestamp(bar.ended_at)
            self.minutes = self.minutes[-self.parameters.maximum_observed_minutes :]
        if event.kind == "market_recovery":
            covered = pd.Timestamp(event.payload["covered_until"])
            if covered > self.market_covered_until:
                self.market_covered_until = covered
        elif event.kind == "completed_bar" and self.last_minute is not None:
            self.market_covered_until = max(self.market_covered_until, self.last_minute)
        self.event_count += 1
        self.last_event_at = event.observed_at.isoformat()

    def dump_state(self) -> dict[str, Any]:
        """导出月份映射和已消费分钟，供运行器严格重放。"""
        return copy.deepcopy(
            {
                "instruments": [
                    row.model_dump(mode="json") for row in self.instruments
                ],
                "active_con_ids": dict(self.active_con_ids),
                "calendar": self.calendar.name,
                "market_covered_until": self.market_covered_until.isoformat(),
                "minutes": self.minutes,
                "last_event_at": self.last_event_at,
                "event_count": self.event_count,
                "last_minute": self.last_minute.isoformat()
                if self.last_minute is not None
                else None,
            }
        )

    def load_state(self, state: dict[str, Any]) -> None:
        """恢复同一月份和日历状态；身份变化须另建冻结发布。"""
        prior = [
            InstrumentSubscription.model_validate(row) for row in state["instruments"]
        ]
        expected = [
            (row.con_id, row.instrument_id, row.multiplier, row.contract_month)
            for row in self.instruments
        ]
        actual = [
            (row.con_id, row.instrument_id, row.multiplier, row.contract_month)
            for row in prior
        ]
        if expected != actual or state["calendar"] != self.calendar.name:
            raise ValueError("观察检查点与冻结月份或日历不一致")
        active = state["active_con_ids"]
        if any(
            con_id not in {row.con_id for row in self.instruments}
            for con_id in active.values()
        ):
            raise ValueError("检查点中的活动月份尚未核验")
        self.active_con_ids = dict(active)
        self.market_covered_until = pd.Timestamp(state["market_covered_until"])
        self.minutes = copy.deepcopy(state["minutes"])
        self.last_minute = (
            pd.Timestamp(state["last_minute"]) if state["last_minute"] else None
        )
        self.last_event_at = state["last_event_at"]
        self.event_count = int(state["event_count"])
        if (
            self.last_event_at is not None
            and datetime.fromisoformat(self.last_event_at).tzinfo is None
        ):
            raise ValueError("观察检查点缺少时区")

    def restore_market_history(self, events: Any) -> None:
        """检查点已保存有限历史；原始日志继续由共用运行器核对。"""
        for stored in events:
            if stored.payload.get("kind") in {"market_recovery", "completed_bar"}:
                end = stored.payload["payload"].get("covered_until")
                if end is not None:
                    self.market_covered_until = max(
                        self.market_covered_until, pd.Timestamp(end)
                    )

    def validate_market_resume(self, now: datetime) -> None:
        """实际开放时段内要求历史已覆盖到当前已结束分钟。"""
        at = pd.Timestamp(now).floor("min")
        if (
            self.calendar.is_trading_minute(at)
            and (at - self.market_covered_until).total_seconds() > 180
        ):
            raise ValueError("期货历史补齐未覆盖当前观察分钟")

    def validate_startup(self, now: datetime) -> None:
        """启动时核对实际合约时段和历史覆盖，保持纯观察。"""
        self.validate_market_resume(now)
