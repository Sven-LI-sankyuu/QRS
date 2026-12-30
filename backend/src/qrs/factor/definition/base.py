"""定义 Factor 的稳定身份、实例键与分版本数值记录合同。

公式模块只负责纯计算。本模块集中校验元数据、输入时间顺序和标准长表，使研究、
组合与查询共用同一套身份和时间语义。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from enum import StrEnum
from typing import Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator

from qrs.data.assets.factor_frame import (
    FACTOR_COLUMNS,
    FACTOR_SCHEMA_VERSION,
    FactorStatus,
    validate_factor_frame,
)


class FactorDirection(StrEnum):
    """描述因子原始值与研究目标的一般方向。"""

    POSITIVE = "positive"
    NEGATIVE = "negative"
    UNKNOWN = "unknown"


class FactorPrimaryKind(StrEnum):
    """按原生输出含义划分唯一主类。"""

    STATE = "state"
    EVENT = "event"


class FactorDependencyScope(StrEnum):
    """描述原生公式依赖单资产还是多个资产。"""

    SINGLE_ASSET = "single_asset"
    CROSS_ASSET = "cross_asset"


class FactorValueDomain(StrEnum):
    """描述原生输出的数值类型。"""

    CONTINUOUS = "continuous"
    BINARY = "binary"
    ORDINAL = "ordinal"


class FactorTags(BaseModel):
    """保存受控的数据来源、经济主题和构造方法标签。"""

    model_config = ConfigDict(extra="forbid")

    source: list[str] = Field(min_length=1)
    theme: list[str] = Field(min_length=1)
    method: list[str] = Field(min_length=1)

    @field_validator("source", "theme", "method")
    @classmethod
    def validate_unique_tags(cls, value: list[str]) -> list[str]:
        """拒绝重复标签，避免筛选和索引产生歧义。"""
        if len(value) != len(set(value)):
            raise ValueError("Factor 标签不能重复")
        return value


class FactorDefinition(BaseModel):
    """保存 Factor 注册表对外暴露的稳定元数据。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "2.0"
    factor_id: str
    name: str
    description: str = Field(min_length=1, pattern=r"\S")
    formula: str = Field(min_length=1, pattern=r"\S")
    direction: FactorDirection
    primary_kind: FactorPrimaryKind
    tags: FactorTags
    update_rule: str = "scheduled"
    dependency_scope: FactorDependencyScope = FactorDependencyScope.SINGLE_ASSET
    value_domain: FactorValueDomain = FactorValueDomain.CONTINUOUS
    input_frequency: str = "1d"
    output_frequency: str = "1d"
    data_requirements: list[str]
    field_units: dict[str, str]
    output_unit: str = Field(min_length=1, pattern=r"\S")
    time_rule: str = Field(min_length=1, pattern=r"\S")
    default_parameters: dict[str, int | float | str | bool]
    module_path: str
    source_library: str | None = None
    source_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("field_units")
    @classmethod
    def validate_field_units(cls, value: dict[str, str]) -> dict[str, str]:
        """拒绝空单位说明，保留无数值输入公式使用空映射的能力。"""
        if any(not key.strip() or not unit.strip() for key, unit in value.items()):
            raise ValueError("因子输入字段名与单位说明必须非空")
        return value


@dataclass(frozen=True)
class FactorContext:
    """提供由市场层确定的时区和日线决策时刻。"""

    market_timezone: str
    available_time: time
    session_times: dict | None = None

    def __post_init__(self) -> None:
        """在计算前验证市场时区名称。"""
        ZoneInfo(self.market_timezone)


FactorCompute = Callable[
    [dict[str, pd.DataFrame], BaseModel, FactorContext], pd.DataFrame
]
FactorWarmup = Callable[[BaseModel], int]


@dataclass(frozen=True)
class FactorRegistration:
    """关联一项定义、严格参数模型、纯计算入口和预热解析器。"""

    definition: FactorDefinition
    parameter_model: type[BaseModel]
    compute: FactorCompute
    warmup: FactorWarmup
    validate_dependencies: Callable[[], None] | None = None


def normalize_bar_keys(values: pd.Series) -> pd.Series:
    """日频保留日期键，带时区的日内键保留完整 UTC 纳秒。"""
    parsed = pd.to_datetime(values, errors="raise", cache=False)
    if parsed.dt.tz is not None:
        return parsed.dt.tz_convert("UTC")
    if (parsed != parsed.dt.normalize()).any():
        raise ValueError("日内 bar 键必须含时区")
    return parsed.dt.date


def scheduled_bar_times(values: pd.Series, context: FactorContext):
    """日内使用完整收盘时间键，旧日频按明确市场时钟构造。"""
    parsed = pd.to_datetime(values, errors="raise", cache=False)
    if parsed.dt.tz is not None:
        return parsed.dt.tz_convert("UTC")
    if context.session_times is not None:
        clocks = {str(key): stamp for key, stamp in context.session_times.items()}
        result = parsed.dt.strftime("%Y-%m-%d").map(clocks)
        if result.isna().any():
            raise ValueError("因子日期超出冻结决策网格")
        return pd.to_datetime(result, utc=True)
    return pd.to_datetime(
        [
            datetime.combine(
                value, context.available_time, ZoneInfo(context.market_timezone)
            )
            for value in parsed.dt.date
        ],
        utc=True,
    )


def validate_input_frame(
    frame: pd.DataFrame, symbol: str, required_columns: list[str]
) -> pd.DataFrame:
    """校验单个品种的时间键、字段与真实时间顺序。"""
    missing = sorted(set(required_columns) - set(frame.columns))
    if missing:
        raise ValueError(f"Factor 输入 {symbol} 缺少字段: {missing}")
    normalized = frame.copy()
    parsed_dates = pd.to_datetime(normalized["date"], errors="raise", cache=False)
    if parsed_dates.isna().any():
        raise ValueError(f"Factor 输入 {symbol} 存在非法日期")
    normalized["date"] = normalize_bar_keys(normalized["date"])
    if normalized["date"].duplicated().any():
        raise ValueError(f"Factor 输入 {symbol} 存在重复交易日")
    if not normalized["date"].is_monotonic_increasing:
        raise ValueError(f"Factor 输入 {symbol} 的交易日没有严格递增")
    if normalized.empty:
        raise ValueError(f"Factor 输入 {symbol} 为空")
    return normalized.reset_index(drop=True)


def resolve_dependency_times(
    frame: pd.DataFrame,
    symbol: str,
    context: FactorContext,
    dependency_window: int,
) -> pd.DataFrame:
    """按实际输入时刻计算每行派生值最早可见时间。"""
    if dependency_window < 1:
        raise ValueError("Factor 依赖窗口必须为正整数")
    normalized = validate_input_frame(frame, symbol, ["date"])
    scheduled = pd.Series(
        scheduled_bar_times(normalized["date"], context),
        index=normalized.index,
    )
    observed = (
        pd.to_datetime(
            normalized["observed_at" if "observed_at" in normalized else "datetime"],
            utc=True,
            errors="raise",
        )
        if "observed_at" in normalized or "datetime" in normalized
        else scheduled
    )
    available = (
        pd.to_datetime(
            normalized["available_at" if "available_at" in normalized else "datetime"],
            utc=True,
            errors="raise",
        )
        if "available_at" in normalized or "datetime" in normalized
        else scheduled
    )
    observed = pd.Series(observed, index=normalized.index)
    available = pd.Series(available, index=normalized.index)
    if observed.isna().any() or available.isna().any():
        raise ValueError(f"Factor 输入 {symbol} 的时间字段不能为空")
    if (available < observed).any():
        raise ValueError(f"Factor 输入 {symbol} 的 available_at 早于 observed_at")

    def rolling_latest(values: pd.Series) -> pd.Series:
        """返回每行实际依赖窗口内的最晚时刻。"""
        integer_times = values.astype("int64").to_numpy()
        candidates = deque()
        latest = []
        for position, value in enumerate(integer_times):
            while candidates and candidates[0] <= position - dependency_window:
                candidates.popleft()
            while candidates and integer_times[candidates[-1]] <= value:
                candidates.pop()
            candidates.append(position)
            latest.append(integer_times[candidates[0]])
        unit: Literal["D", "s", "ms", "us", "ns"] = getattr(values.dtype, "unit", "ns")
        return pd.Series(
            pd.to_datetime(np.array(latest, dtype="int64"), unit=unit, utc=True),
            index=values.index,
        )

    return pd.DataFrame(
        {
            "date": normalized["date"],
            "observed_at": rolling_latest(observed),
            "available_at": rolling_latest(available),
        }
    )


def build_factor_frame(
    factor_id: str,
    values: dict[str, pd.DataFrame],
    context: FactorContext,
    *,
    factor_key: str | None = None,
) -> pd.DataFrame:
    """把各品种的日期和值组装为原生观测并严格校验。"""
    instance_key = factor_key or factor_id
    records: list[pd.DataFrame] = []
    for instrument_id in sorted(values):
        value_frame = values[instrument_id]
        if list(value_frame.columns) != ["date", "value"]:
            raise ValueError(f"Factor {factor_id} 的内部输出字段不符合合同")
        part = value_frame.copy()
        part["date"] = normalize_bar_keys(part["date"])
        numeric = pd.to_numeric(part["value"], errors="raise")
        finite_mask = numeric.notna()
        if not np.isfinite(numeric.loc[finite_mask].to_numpy(dtype=float)).all():
            raise ValueError(f"Factor {factor_id} 输出包含无穷值")
        moments = scheduled_bar_times(part["date"], context)
        status = pd.Series(
            np.where(
                numeric.isna(), FactorStatus.WARMUP.value, FactorStatus.VALID.value
            ),
            index=part.index,
            dtype="object",
        )
        part = pd.DataFrame(
            {
                "schema_version": FACTOR_SCHEMA_VERSION,
                "date": part["date"],
                "observed_at": moments,
                "available_at": moments,
                "decision_at": moments,
                "instrument_id": instrument_id,
                "factor_id": factor_id,
                "factor_key": instance_key,
                "output_key": instance_key,
                "stage": "raw",
                "value": numeric,
                "status": status,
            }
        )
        records.append(part)
    if not records:
        raise ValueError(f"Factor {factor_id} 没有输入品种")
    result = pd.concat(records, ignore_index=True)[FACTOR_COLUMNS]
    validate_factor_frame(result)
    return result.sort_values(
        ["decision_at", "instrument_id", "factor_key"]
    ).reset_index(drop=True)


def coerce_factor_frame(values: pd.DataFrame) -> pd.DataFrame:
    """把 1.0 日线长表显式提升为 2.0 记录，供旧公开调用兼容。"""
    result = values.copy()
    legacy = {"date", "instrument_id", "factor_id", "value", "available_at"}
    if not legacy.issubset(result.columns):
        missing = sorted(legacy - set(result.columns))
        raise ValueError(f"Factor 输入缺少字段: {missing}")
    result["available_at"] = pd.to_datetime(
        result["available_at"], utc=True, errors="raise", cache=False
    )
    result["schema_version"] = result.get("schema_version", FACTOR_SCHEMA_VERSION)
    result["observed_at"] = pd.to_datetime(
        result.get("observed_at", result["available_at"]),
        utc=True,
        errors="raise",
        cache=False,
    )
    result["decision_at"] = pd.to_datetime(
        result.get("decision_at", result["available_at"]),
        utc=True,
        errors="raise",
        cache=False,
    )
    result["factor_key"] = result.get("factor_key", result["factor_id"]).astype(str)
    result["output_key"] = result.get("output_key", result["factor_key"]).astype(str)
    result["stage"] = result.get("stage", "raw")
    numeric = pd.to_numeric(result["value"], errors="raise")
    result["value"] = numeric
    default_status = pd.Series(
        np.where(
            numeric.isna(),
            FactorStatus.INPUT_MISSING.value,
            FactorStatus.VALID.value,
        ),
        index=result.index,
    )
    if "status" not in result:
        result["status"] = default_status
    result["date"] = normalize_bar_keys(result["date"])
    extra_columns = [
        column for column in result.columns if column not in FACTOR_COLUMNS
    ]
    normalized = result[[*FACTOR_COLUMNS, *extra_columns]].copy()
    validate_factor_frame(normalized)
    return normalized


def instrument_id_for_frame(frame: pd.DataFrame, source_symbol: str) -> str:
    """从标准 Bar 读取唯一品种身份，测试夹具可显式使用传入键。"""
    if "instrument_id" not in frame.columns:
        return source_symbol
    identifiers = frame["instrument_id"].dropna().astype(str).unique().tolist()
    if len(identifiers) != 1:
        raise ValueError(f"Factor 输入 {source_symbol} 的 instrument_id 不唯一")
    return str(identifiers[0])


def parameter_values(model: BaseModel) -> dict[str, Any]:
    """返回经过 Pydantic 校验的普通参数字典。"""
    return model.model_dump(mode="python")
