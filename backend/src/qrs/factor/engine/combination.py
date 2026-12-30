"""实现按局部实例和决策时刻对齐的静态及滚动 Factor 组合。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from qrs.data.assets.factor_frame import (
    FACTOR_COLUMNS,
    FACTOR_SCHEMA_VERSION,
    FactorStatus,
    validate_factor_frame,
)
from qrs.factor.definition.base import coerce_factor_frame


@dataclass(frozen=True)
class FactorCombinationResult:
    """保存组合分数、逐项贡献和实际权重。"""

    values: pd.DataFrame
    contributions: pd.DataFrame


def equal_factor_weights(factor_keys: list[str]) -> dict[str, float]:
    """返回方向已经统一后的等权 Factor 实例权重。"""
    if not factor_keys or len(set(factor_keys)) != len(factor_keys):
        raise ValueError("factor_keys 不能为空或重复")
    weight = 1.0 / len(factor_keys)
    return {factor_key: weight for factor_key in factor_keys}


def rolling_ic_weights(
    ic_history: pd.DataFrame,
    *,
    lookback: int = 60,
    min_periods: int = 2,
    information_ratio: bool = False,
    decision_at: datetime | pd.Timestamp | None = None,
    maturity_at: pd.Series | None = None,
) -> dict[str, float]:
    """只使用决策前已成熟的历史 IC 生成标准化权重。"""
    if lookback < 2 or min_periods < 2 or min_periods > lookback:
        raise ValueError("滚动 IC 的窗口和最低有效期数非法")
    sample = ic_history.copy()
    if maturity_at is not None:
        if len(maturity_at) != len(sample):
            raise ValueError("标签成熟时间与 IC 历史长度不一致")
        if decision_at is None:
            raise ValueError("提供标签成熟时间时必须提供 decision_at")
        mature = pd.to_datetime(maturity_at, utc=True, errors="raise")
        cutoff = pd.Timestamp(decision_at)
        cutoff = (
            cutoff.tz_localize("UTC")
            if cutoff.tzinfo is None
            else cutoff.tz_convert("UTC")
        )
        sample = sample.loc[mature <= cutoff]
    sample = sample.tail(lookback).astype(float)
    if len(sample) < min_periods:
        raise ValueError(
            f"滚动 IC 权重只有 {len(sample)} 个成熟时期，少于 {min_periods}"
        )
    if sample.empty or sample.isna().any().any():
        raise ValueError("滚动 IC 权重不允许静默丢弃无效组件或时期")
    score = sample.mean()
    if information_ratio:
        deviation = sample.std(ddof=1)
        if (deviation <= 0).any() or deviation.isna().any():
            raise ValueError("IC 信息比率存在常数或无效组件")
        score = score / deviation
    if not np.isfinite(score.to_numpy(dtype=float)).all():
        raise ValueError("滚动 IC 无法产生有限权重")
    scale = float(score.abs().sum())
    if scale <= 0:
        raise ValueError("滚动 IC 无法产生非零组合权重")
    return {str(key): float(value / scale) for key, value in score.items()}


def shrinkage_linear_weights(
    factor_returns: pd.DataFrame,
    *,
    shrinkage: float = 0.2,
    ridge: float = 1e-4,
) -> dict[str, float]:
    """以收缩协方差和岭项求解稳定的线性 Factor 权重。"""
    if factor_returns.empty or factor_returns.shape[1] < 2:
        raise ValueError("收缩线性组合至少需要两个 Factor")
    if not 0 <= shrinkage <= 1 or ridge < 0:
        raise ValueError("收缩比例或岭参数非法")
    if factor_returns.isna().any().any():
        raise ValueError("收缩线性组合不允许静默丢弃缺失组件")
    sample = factor_returns.astype(float)
    if len(sample) < 3:
        raise ValueError("收缩线性组合至少需要三个完整时期")
    covariance = sample.cov().to_numpy()
    diagonal = np.diag(np.diag(covariance))
    shrunk = (1 - shrinkage) * covariance + shrinkage * diagonal
    shrunk += np.eye(shrunk.shape[0]) * ridge
    expected = sample.mean().to_numpy()
    raw = np.linalg.solve(shrunk, expected)
    scale = float(np.abs(raw).sum())
    if not np.isfinite(raw).all() or scale <= 0:
        raise RuntimeError("收缩线性组合无法产生有限权重")
    return {
        str(column): float(weight / scale)
        for column, weight in zip(sample.columns, raw, strict=True)
    }


def _instance_key(frame: pd.DataFrame) -> str:
    """读取一个组合输入唯一的局部实例键。"""
    keys = frame["factor_key"].dropna().astype(str).unique().tolist()
    if len(keys) != 1:
        raise ValueError("每个 Factor 组合输入只能包含一个 factor_key")
    return str(keys[0])


def _aligned_component(
    frame: pd.DataFrame,
    grid: pd.DataFrame,
    factor_key: str,
    max_age_seconds: int | None,
) -> pd.DataFrame:
    """解析最近观测，并让明确零值或缺失状态阻断旧值延续。"""
    source = frame[["date", "instrument_id", "available_at", "value", "status"]].copy()
    source["available_at"] = pd.to_datetime(source["available_at"], utc=True)
    event_like = "event_id" in frame or (
        source["status"].astype(str).eq(FactorStatus.CONFIRMED_NO_EVENT.value).any()
    )
    parts: list[pd.DataFrame] = []
    for instrument_id, decisions in grid.groupby("instrument_id", sort=True):
        candidate = source.loc[source["instrument_id"] == instrument_id].sort_values(
            "available_at"
        )
        left = decisions.sort_values("decision_at")
        if candidate.empty:
            aligned = left.copy()
            aligned[factor_key] = np.nan
            aligned[f"{factor_key}__available_at"] = pd.NaT
            aligned[f"{factor_key}__status"] = FactorStatus.INPUT_MISSING.value
        else:
            aligned = pd.merge_asof(
                left,
                candidate.rename(
                    columns={
                        "date": f"{factor_key}__source_date",
                        "value": factor_key,
                        "available_at": f"{factor_key}__available_at",
                        "status": f"{factor_key}__status",
                    }
                ).drop(columns="instrument_id"),
                left_on="decision_at",
                right_on=f"{factor_key}__available_at",
                direction="backward",
                allow_exact_matches=True,
            )
            status_column = f"{factor_key}__status"
            consumable = (
                aligned[status_column]
                .astype(str)
                .isin(
                    [
                        FactorStatus.VALID.value,
                        FactorStatus.CONFIRMED_NO_EVENT.value,
                    ]
                )
                & aligned[factor_key].notna()
            )
            if event_like:
                same_observation_date = (
                    pd.to_datetime(aligned[f"{factor_key}__source_date"]).dt.date
                    == pd.to_datetime(aligned["date"]).dt.date
                )
                consumable &= same_observation_date
                aligned.loc[~same_observation_date, status_column] = (
                    FactorStatus.NOT_APPLICABLE.value
                )
            aligned.loc[~consumable, factor_key] = np.nan
        if max_age_seconds is not None:
            age = (
                aligned["decision_at"]
                - pd.to_datetime(aligned[f"{factor_key}__available_at"], utc=True)
            ).dt.total_seconds()
            aligned.loc[age > max_age_seconds, factor_key] = np.nan
            aligned.loc[age > max_age_seconds, f"{factor_key}__status"] = (
                FactorStatus.STALE.value
            )
        aligned = aligned.drop(columns=[f"{factor_key}__source_date"], errors="ignore")
        parts.append(aligned)
    return pd.concat(parts, ignore_index=True)


def combine_factor_instances(
    values: list[pd.DataFrame],
    weights: dict[str, float],
    *,
    output_key: str = "combined",
    max_age_seconds: int | None = None,
    require_all: bool = True,
) -> FactorCombinationResult:
    """在共同决策网格上合成局部实例并记录逐项线性贡献。"""
    if not values:
        raise ValueError("Factor 组合输入不能为空")
    normalized = [coerce_factor_frame(frame) for frame in values]
    observed = [_instance_key(frame) for frame in normalized]
    if len(set(observed)) != len(observed):
        raise ValueError(f"Factor 组合输入重复: {observed}")
    if set(weights) != set(observed):
        raise ValueError("Factor 组合权重与输入 factor_key 不一致")
    if not output_key or output_key in observed:
        raise ValueError("组合 output_key 为空或与组件实例冲突")
    grid = pd.concat(
        [frame[["date", "instrument_id", "decision_at"]] for frame in normalized],
        ignore_index=True,
    ).drop_duplicates()
    grid["decision_at"] = pd.to_datetime(grid["decision_at"], utc=True)
    aligned = grid.sort_values(["instrument_id", "decision_at"]).reset_index(drop=True)
    for frame, key in zip(normalized, observed, strict=True):
        component = _aligned_component(frame, grid, key, max_age_seconds)
        aligned = aligned.merge(
            component,
            on=["date", "instrument_id", "decision_at"],
            how="left",
            validate="one_to_one",
        )
    missing = aligned[observed].isna().any(axis=1)
    if require_all and missing.any():
        first = aligned.loc[missing, ["decision_at", "instrument_id"]].iloc[0]
        raise ValueError(
            "组合必要输入缺失: "
            f"{first['instrument_id']}@{first['decision_at'].isoformat()}"
        )
    actual_weights = pd.DataFrame(
        {key: np.where(aligned[key].notna(), weights[key], 0.0) for key in observed}
    )
    if not require_all:
        scale = actual_weights.abs().sum(axis=1)
        if (scale <= 0).any():
            raise ValueError("组合在部分决策格没有任何有效组件")
        actual_weights = actual_weights.div(scale, axis=0)
    contributions: list[pd.DataFrame] = []
    for key in observed:
        contribution = aligned[key].fillna(0.0) * actual_weights[key]
        contributions.append(
            pd.DataFrame(
                {
                    "date": aligned["date"],
                    "decision_at": aligned["decision_at"],
                    "instrument_id": aligned["instrument_id"],
                    "output_key": output_key,
                    "component_key": key,
                    "component_value": aligned[key],
                    "component_status": aligned[f"{key}__status"],
                    "weight": actual_weights[key],
                    "contribution": contribution,
                }
            )
        )
    contribution_frame = pd.concat(contributions, ignore_index=True)
    score = contribution_frame.groupby(
        ["date", "decision_at", "instrument_id", "output_key"], sort=True
    )["contribution"].sum()
    result = score.reset_index().rename(columns={"contribution": "value"})
    availability_columns = [f"{key}__available_at" for key in observed]
    availability = aligned[
        ["date", "decision_at", "instrument_id", *availability_columns]
    ].copy()
    availability["available_at"] = availability[availability_columns].max(axis=1)
    result = result.merge(
        availability[["date", "decision_at", "instrument_id", "available_at"]],
        on=["date", "decision_at", "instrument_id"],
        how="left",
        validate="one_to_one",
    )
    result["observed_at"] = result["available_at"]
    result["schema_version"] = FACTOR_SCHEMA_VERSION
    result["factor_id"] = "combined"
    result["factor_key"] = output_key
    result["stage"] = "combined"
    result["status"] = FactorStatus.VALID.value
    result = result[FACTOR_COLUMNS]
    validate_factor_frame(result)
    return FactorCombinationResult(
        values=result.sort_values(["decision_at", "instrument_id"]).reset_index(
            drop=True
        ),
        contributions=contribution_frame.sort_values(
            ["decision_at", "instrument_id", "component_key"]
        ).reset_index(drop=True),
    )


def combine_factor_instances_rolling(
    values: list[pd.DataFrame],
    ic_history: pd.DataFrame,
    *,
    output_key: str,
    lookback: int,
    min_periods: int,
    information_ratio: bool,
    max_age_seconds: int | None = None,
    require_all: bool = True,
) -> FactorCombinationResult:
    """按每个决策时刻之前已成熟的 IC 历史拟合并应用组合权重。"""
    keys = [_instance_key(coerce_factor_frame(frame)) for frame in values]
    required = {"date", "label_mature_at", *keys}
    missing = sorted(required - set(ic_history.columns))
    if missing:
        raise ValueError(f"滚动组合 IC 历史缺少字段: {missing}")
    history = ic_history.copy()
    history["date"] = pd.to_datetime(history["date"], utc=True, errors="raise")
    history["label_mature_at"] = pd.to_datetime(
        history["label_mature_at"], utc=True, errors="raise"
    )
    if history.duplicated("date").any():
        raise ValueError("滚动组合 IC 历史日期不能重复")
    history = history.sort_values("date").reset_index(drop=True)
    aligned = combine_factor_instances(
        values,
        equal_factor_weights(keys),
        output_key=output_key,
        max_age_seconds=max_age_seconds,
        require_all=require_all,
    )
    decisions = (
        pd.to_datetime(aligned.contributions["decision_at"], utc=True)
        .drop_duplicates()
        .sort_values()
    )
    schedules: list[pd.DataFrame] = []
    for decision_at in decisions:
        eligible = history.loc[history["label_mature_at"] <= decision_at].tail(lookback)
        if len(eligible) < min_periods:
            continue
        weights = rolling_ic_weights(
            eligible[keys],
            lookback=lookback,
            min_periods=min_periods,
            information_ratio=information_ratio,
        )
        schedules.append(
            pd.DataFrame(
                {
                    "decision_at": decision_at,
                    "component_key": keys,
                    "weight": [weights[key] for key in keys],
                    "fit_start": eligible["date"].iloc[0],
                    "fit_end": eligible["date"].iloc[-1],
                    "fit_cutoff": decision_at,
                    "fit_period_count": len(eligible),
                    "weight_method": (
                        "rolling_information_ratio"
                        if information_ratio
                        else "rolling_ic"
                    ),
                }
            )
        )
    if not schedules:
        raise ValueError(f"滚动组合没有决策时刻具备至少 {min_periods} 个已成熟有效期")
    schedule = pd.concat(schedules, ignore_index=True)
    contributions = aligned.contributions.drop(columns="weight").merge(
        schedule,
        on=["decision_at", "component_key"],
        how="inner",
        validate="many_to_one",
    )
    contributions["contribution"] = (
        contributions["component_value"] * contributions["weight"]
    )
    scores = (
        contributions.groupby(
            ["date", "decision_at", "instrument_id", "output_key"], sort=True
        )["contribution"]
        .sum()
        .reset_index(name="value")
    )
    metadata = aligned.values.drop(columns="value")
    result = scores.merge(
        metadata,
        on=["date", "decision_at", "instrument_id", "output_key"],
        how="left",
        validate="one_to_one",
    )
    result = result[FACTOR_COLUMNS]
    validate_factor_frame(result)
    return FactorCombinationResult(
        values=result.sort_values(["decision_at", "instrument_id"]).reset_index(
            drop=True
        ),
        contributions=contributions.sort_values(
            ["decision_at", "instrument_id", "component_key"]
        ).reset_index(drop=True),
    )


def combine_factor_values(
    values: list[pd.DataFrame], weights: dict[str, float]
) -> pd.DataFrame:
    """兼容旧调用并返回局部实例组合分数。"""
    keys: list[str] = []
    normalized: list[pd.DataFrame] = []
    for frame in values:
        item = coerce_factor_frame(frame)
        key = _instance_key(item)
        keys.append(key)
        normalized.append(item)
    if set(weights) != set(keys):
        raise ValueError("Factor 组合权重与输入 factor_key 不一致")
    output_key = "combined:" + "+".join(sorted(keys))
    return combine_factor_instances(
        normalized,
        weights,
        output_key=output_key,
        require_all=True,
    ).values


def process_cross_section(
    values: pd.DataFrame, instances: list[dict[str, Any]]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """用研究声明的方向和标准化处理当时的一个完整截面。"""
    from qrs.factor.engine.processing import (
        FactorNormalization,
        normalize_cross_section,
    )

    directed = values.copy()
    processed = values.copy()
    for item in instances:
        key = item["factor_key"]
        processing = item["processing"]
        directed[key] = values[key] * processing.get("direction_multiplier", 1)
        processed[key] = normalize_cross_section(
            directed[key], FactorNormalization(processing["normalization"])
        )
    if not np.isfinite(processed.to_numpy()).all():
        raise ValueError("截面标准化缺少有效离散度")
    return directed.rank(ascending=False), processed


def score_cross_section(
    processed: pd.DataFrame,
    combinations: list[dict[str, Any]],
    rolling_weights: dict[str, float] | None = None,
    frozen: pd.DataFrame | None = None,
) -> tuple[dict[str, float], pd.DataFrame, pd.Series]:
    """消费已发布或本次同源计算的分数。逐日模式只按依赖顺序计算一次。"""
    scores = processed.copy()
    for node in combinations:
        key = node["output_key"]
        actual = rolling_weights if rolling_weights is not None else node["weights"]
        contributions = scores[list(actual)].mul(pd.Series(actual), axis=1)
        if frozen is None:
            scores[key] = contributions.sum(axis=1)
        else:
            if (
                key not in frozen
                or set(frozen.index) != set(processed.index)
                or not np.isfinite(frozen[key]).all()
            ):
                raise ValueError(f"调仓缺少必要合成分数 {key}")
            scores[key] = frozen[key]
    return actual, contributions, scores[key]
