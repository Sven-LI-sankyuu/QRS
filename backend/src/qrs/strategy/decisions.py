"""保存策略当时的有限解释；身份与交易请求独立，两端使用同一校验合同。"""

import hashlib
import json
import math
from datetime import date, datetime
from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class IndicatorDefinition(BaseModel):
    """以稳定键引用本次决策的原始标量。显示名独立于数值和参数。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    key: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    metric: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=80)
    unit: str = Field(default="price", min_length=1, max_length=32)
    pane: Literal["overlay", "subpane"] = "overlay"
    parameters: dict[str, int | float | str] = Field(
        default_factory=dict, max_length=12
    )


class DecisionRecord(BaseModel):
    """一次实际决策及其输入引用，查询只读取原记录。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    decision_id: str = Field(min_length=1, max_length=160)
    decision_at: AwareDatetime
    session_date: date
    instrument_id: str | None = Field(default=None, max_length=160)
    reason_code: str | None = Field(default=None, max_length=80)
    summary: str | None = Field(default=None, max_length=500)
    purpose: Literal["rebalance", "risk"] | None = None
    context_metrics: dict[str, bool | int | float | str | None] = Field(
        default_factory=dict
    )
    indicators: list[IndicatorDefinition] = Field(default_factory=list, max_length=32)
    input_version: str | None = Field(default=None, max_length=256)
    input_event_id: str | None = Field(default=None, max_length=256)
    available_at: AwareDatetime | None = None
    bar_open_at: AwareDatetime | None = None
    bar_close_at: AwareDatetime | None = None
    trigger_timing: Literal["bar_open", "intrabar", "bar_close", "scheduled"] | None = (
        None
    )
    reference_price: float | None = Field(default=None, allow_inf_nan=False)
    deployment_id: str | None = None
    release_id: str | None = None

    @field_validator("context_metrics", mode="before")
    @classmethod
    def bounded_scalars(cls, values):
        """拒绝嵌套、大文本、非有限数及隐式类型转换。"""
        if not isinstance(values, dict) or len(values) > 32:
            raise ValueError("决策指标必须为至多 32 项的标量字典")
        for key, value in values.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 80:
                raise ValueError("决策指标键长度必须为 1 至 80")
            if value is not None and type(value) not in {bool, int, float, str}:
                raise ValueError("决策指标只允许数值、布尔、短文本或空值")
            if isinstance(value, str) and len(value) > 256:
                raise ValueError("决策指标文本超过 256 字符")
            if type(value) in {int, float} and not math.isfinite(value):
                raise ValueError("决策指标必须为有限数")
        if len(json.dumps(values, ensure_ascii=False).encode()) > 8192:
            raise ValueError("决策指标超过 8192 字节")
        return values

    @model_validator(mode="after")
    def visible_input(self):
        """输入引用不能声明来自决策之后；文本本身仅为策略自述。"""
        if len({i.key for i in self.indicators}) != len(self.indicators):
            raise ValueError("决策指标声明重复")
        for definition in self.indicators:
            if type(self.context_metrics.get(definition.metric)) not in (int, float):
                raise ValueError("指标声明必须引用实际数值")
            if len(definition.model_dump_json().encode()) > 2048:
                raise ValueError("指标参数过长")
        if self.available_at is not None and self.available_at > self.decision_at:
            raise ValueError("决策输入尚不可见")
        if (self.bar_open_at is None) != (self.bar_close_at is None):
            raise ValueError("信号 K 线起止时刻须同时记录")
        if self.bar_open_at is not None:
            if self.bar_open_at >= self.bar_close_at:
                raise ValueError("信号 K 线区间无效")
            if (
                self.trigger_timing == "bar_close"
                and self.decision_at < self.bar_close_at
            ):
                raise ValueError("收盘确认决策早于信号 K 线收盘")
            if (
                self.trigger_timing in {"bar_open", "intrabar"}
                and not self.bar_open_at <= self.decision_at <= self.bar_close_at
            ):
                raise ValueError("开盘或盘中决策超出信号 K 线区间")
        return self


def decision_identity(strategy: str, input_id: str, at: datetime, ordinal: int) -> str:
    """用实际输入和序号标识决策，解释开关及解释文字不参与身份。"""
    if at.utcoffset() is None:
        raise ValueError("决策时刻必须包含时区")
    raw = json.dumps([strategy, input_id, at.isoformat(), ordinal], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:40]


def decision_frame(records):
    """Parquet 保存指标 JSON 标量，避免不同决策的字典键扩成不受限联合结构。"""
    import pandas as pd

    rows = []
    for record in records:
        row = DecisionRecord.model_validate(record).model_dump(mode="json")
        row["context_metrics_json"] = json.dumps(
            row.pop("context_metrics"), ensure_ascii=False
        )
        row["indicators_json"] = json.dumps(row.pop("indicators"), ensure_ascii=False)
        rows.append(row)
    columns = [
        key
        for key in DecisionRecord.model_fields
        if key not in {"context_metrics", "indicators"}
    ]
    # 数值列和 pandas 3 的文本列都会把混合列中的 None 推断成 NaN。
    # 保留已校验的 Python 标量，供指标冻结时逐条还原决策。
    return pd.DataFrame(
        rows,
        columns=[*columns, "context_metrics_json", "indicators_json"],
        dtype=object,
    )


def capture_decision(
    strategy,
    *,
    decision_at,
    reason_code=None,
    summary=None,
    context_metrics=None,
    instrument_id=None,
    purpose=None,
    bar_open_at=None,
    bar_close_at=None,
    trigger_timing=None,
    reference_price=None,
):
    """从注入上下文记录一次判断，先交给现有持久审计，再公开其关联身份。"""
    from qrs.data.instruments.calendar import session_date

    context = strategy.decision_context
    at = context.get("decision_at", decision_at)
    input_id = context.get("input_event_id", str(decision_at.isoformat()))
    ordinals = getattr(strategy, "_decision_ordinals", {})
    ordinal = ordinals.get(input_id, 0)
    ordinals[input_id] = ordinal + 1
    strategy._decision_ordinals = ordinals
    record = DecisionRecord(
        decision_id=decision_identity(strategy.strategy_name, input_id, at, ordinal),
        decision_at=at,
        session_date=session_date(
            at.isoformat(),
            context.get(
                "calendar",
                getattr(strategy.strategy_engine, "decision_calendar", "XNYS"),
            ),
            context.get(
                "timezone",
                getattr(
                    strategy.strategy_engine, "decision_timezone", "America/New_York"
                ),
            ),
        ),
        instrument_id=instrument_id,
        reason_code=reason_code,
        summary=summary,
        context_metrics={
            **context.get("context_metrics", {}),
            **(context_metrics or {}),
        },
        indicators=context.get("indicators", []),
        purpose=purpose,
        input_event_id=input_id,
        input_version=context.get(
            "input_version", getattr(strategy.strategy_engine, "input_identity", None)
        ),
        available_at=context.get("available_at", decision_at),
        bar_open_at=bar_open_at or context.get("bar_open_at"),
        bar_close_at=bar_close_at or context.get("bar_close_at"),
        trigger_timing=trigger_timing or context.get("trigger_timing"),
        reference_price=reference_price
        if reference_price is not None
        else context.get("reference_price"),
    )
    sink = getattr(strategy.strategy_engine, "record_decision", None)
    if sink is not None:
        sink(strategy, record)
    strategy.decision_records.append(record.model_dump(mode="json"))
    strategy.current_decision_id = record.decision_id
    return record.decision_id
