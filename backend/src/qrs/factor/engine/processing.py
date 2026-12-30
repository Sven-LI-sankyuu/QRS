"""提供按实例、阶段和决策时刻隔离的横截面 Factor 处理。"""

from __future__ import annotations

from enum import StrEnum

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.data.assets.factor_frame import (
    FACTOR_COLUMNS,
    FactorStatus,
    validate_factor_frame,
)
from qrs.factor.definition.base import coerce_factor_frame
from qrs.factor.evaluation.exposures import build_pit_exposures

__all__ = [
    "FactorNormalization",
    "FactorProcessingConfig",
    "process_factor_values",
    "normalize_cross_section",
    "build_pit_exposures",
]


class FactorNormalization(StrEnum):
    """列出稳定支持的横截面标准化方法。"""

    RAW = "raw"
    RANK = "rank"
    ZSCORE = "zscore"
    ROBUST_ZSCORE = "robust_zscore"


class FactorProcessingConfig(BaseModel):
    """冻结因子方向、去极值、标准化和状态有效期。"""

    model_config = ConfigDict(extra="forbid")

    direction_multiplier: int = Field(
        default=1,
        ge=-1,
        le=1,
        description="原始值的方向乘数，只允许 1 或 -1；在横截面处理前应用。",
    )
    winsorize_lower: float | None = Field(
        default=None,
        ge=0,
        le=1,
        description=(
            "横截面去极值的下分位数，0至1；须与上分位数同时设置，null 表示不去极值。"
        ),
    )
    winsorize_upper: float | None = Field(
        default=None,
        ge=0,
        le=1,
        description=(
            "横截面去极值的上分位数，0至1；须高于下分位数，null 表示不去极值。"
        ),
    )
    normalization: FactorNormalization = Field(
        default=FactorNormalization.RAW,
        description=(
            "横截面标准化：raw 保留原值，rank 使用平均秩百分位，"
            "zscore 使用均值和总体标准差，robust_zscor"
            "e 使用中位数和绝对偏差。"
        ),
    )
    max_age_seconds: int | None = Field(
        default=None,
        ge=0,
        description=(
            "数值允许沿用的最长秒数；null 表示不增加此项期限，仍遵守原数据的可用时间。"
        ),
    )
    neutralize_industry: bool = Field(default=False, description="按当日可知行业残差化")
    neutralize_size: bool = Field(default=False, description="按当日对数市值残差化")
    neutralize_beta: bool = Field(default=False, description="按过去窗口市场Beta残差化")
    neutralize_volatility: bool = Field(
        default=False, description="按截至决策时完整20期收益的历史波动率残差化"
    )
    min_neutralization_obs: int = Field(
        default=8, ge=2, description="残差化最少完整样本数"
    )
    neutralize_before_normalize: bool = Field(
        default=True, description="是否在标准化前中性化"
    )

    @model_validator(mode="after")
    def validate_processing(self) -> FactorProcessingConfig:
        """拒绝无方向和倒置的分位数边界。"""
        if self.direction_multiplier == 0:
            raise ValueError("direction_multiplier 只能为 -1 或 1")
        if (self.winsorize_lower is None) != (self.winsorize_upper is None):
            raise ValueError("去极值上下分位数必须同时提供")
        if (
            self.winsorize_lower is not None
            and self.winsorize_upper is not None
            and self.winsorize_lower >= self.winsorize_upper
        ):
            raise ValueError("winsorize_lower 必须小于 winsorize_upper")
        return self


def normalize_cross_section(
    values: pd.Series, method: FactorNormalization
) -> pd.Series:
    """在一个实例和决策时刻的横截面内执行选定标准化。"""
    if method is FactorNormalization.RAW:
        return values
    if method is FactorNormalization.RANK:
        return values.rank(method="average", pct=True)
    if method is FactorNormalization.ZSCORE:
        scale = values.std(ddof=0)
        return (values - values.mean()) / scale if scale > 0 else values * np.nan
    median = values.median()
    mad = (values - median).abs().median()
    return (values - median) / (1.4826 * mad) if mad > 0 else values * np.nan


def process_factor_values(
    values: pd.DataFrame,
    config: FactorProcessingConfig,
    *,
    eligible_instruments: set[str] | None = None,
    exposures: pd.DataFrame | None = None,
    universe_mask: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """只用决策时已经可见的合格资产构造实例横截面。"""
    result = coerce_factor_frame(values)
    requested = [
        column
        for column, enabled in (
            ("industry", config.neutralize_industry),
            ("log_market_cap", config.neutralize_size),
            ("beta", config.neutralize_beta),
            ("historical_volatility_20", config.neutralize_volatility),
        )
        if enabled
    ]
    if requested:
        if exposures is None or set(requested) - set(exposures.columns):
            raise ValueError(f"中性化缺少请求的暴露列: {requested}")
        exposure = exposures.reset_index().copy()
        if not {"date", "symbol"}.issubset(exposure):
            raise ValueError("暴露必须按(date, symbol)对齐")
        from qrs.factor.definition.base import normalize_bar_keys

        exposure["date"] = normalize_bar_keys(exposure.date)
        if exposure.duplicated(["date", "symbol"]).any():
            raise ValueError("中性化暴露存在重复键")
        result["symbol"] = result.instrument_id.str.split(":").str[-1]
        result = result.merge(
            exposure[["date", "symbol", *requested]],
            on=["date", "symbol"],
            how="left",
            validate="many_to_one",
        )
        result["neutralization_status"] = "not_evaluated"
    if universe_mask is not None:
        mask = universe_mask.copy()
        from qrs.factor.definition.base import normalize_bar_keys

        mask.index = pd.Index(normalize_bar_keys(pd.Series(mask.index)))
        symbols = result.instrument_id.str.split(":").str[-1]
        selected = pd.MultiIndex.from_arrays([result.date, symbols])
        eligible = (
            mask.rename_axis(index="date", columns="symbol").stack().reindex(selected)
        )
        if eligible.isna().any() or not all(
            pd.api.types.is_bool_dtype(dtype) for dtype in mask.dtypes
        ):
            raise ValueError("universe_mask 必须为完整布尔网格")
        excluded = ~eligible.to_numpy(dtype=bool)
        result.loc[excluded, "value"] = np.nan
        result.loc[excluded, "status"] = FactorStatus.NOT_APPLICABLE.value
    if "event_triggered" not in result:
        event_like = (
            "event_id" in result
            or result["status"]
            .astype(str)
            .eq(FactorStatus.CONFIRMED_NO_EVENT.value)
            .any()
        )
        if event_like:
            result["event_triggered"] = (
                result["event_id"].notna()
                if "event_id" in result
                else result["status"].astype(str).eq(FactorStatus.VALID.value)
                & result["value"].eq(1)
            )
    result["value"] = result["value"] * config.direction_multiplier
    available = pd.to_datetime(result["available_at"], utc=True)
    decision = pd.to_datetime(result["decision_at"], utc=True)
    not_yet_available = available > decision
    result.loc[not_yet_available, "value"] = np.nan
    result.loc[not_yet_available, "status"] = FactorStatus.NOT_YET_AVAILABLE.value
    if config.max_age_seconds is not None:
        age = (decision - available).dt.total_seconds()
        stale = age > config.max_age_seconds
        result.loc[stale, "value"] = np.nan
        result.loc[stale, "status"] = FactorStatus.STALE.value
    if eligible_instruments is not None:
        ineligible = ~result["instrument_id"].astype(str).isin(eligible_instruments)
        result.loc[ineligible, "value"] = np.nan
        result.loc[ineligible, "status"] = FactorStatus.NOT_APPLICABLE.value

    keys = ["factor_key", "output_key", "stage", "decision_at"]
    if not requested:
        return _process_unneutralized(result, config, keys)

    def transform(group: pd.DataFrame) -> pd.DataFrame:
        """处理一个实例在一个决策时刻的可见横截面。"""
        valid_mask = (
            group["status"]
            .astype(str)
            .isin([FactorStatus.VALID.value, FactorStatus.CONFIRMED_NO_EVENT.value])
            & group["value"].notna()
        )
        valid = group.loc[valid_mask, "value"]
        if config.winsorize_lower is not None and not valid.empty:
            upper_quantile = config.winsorize_upper
            if upper_quantile is None:
                raise RuntimeError("已经校验的去极值上分位数意外缺失")
            lower = valid.quantile(config.winsorize_lower)
            upper = valid.quantile(upper_quantile)
            group.loc[valid.index, "value"] = valid.clip(lower, upper)
        valid = group.loc[valid_mask, "value"]
        if requested and config.neutralize_before_normalize:
            _neutralize(group, valid_mask, requested, config)
        group.loc[valid.index, "value"] = normalize_cross_section(
            group.loc[valid.index, "value"], config.normalization
        )
        if requested and not config.neutralize_before_normalize:
            _neutralize(group, valid_mask & group.value.notna(), requested, config)
        undefined = valid_mask & group["value"].isna()
        group.loc[undefined, "status"] = FactorStatus.NOT_APPLICABLE.value
        if valid_mask.any():
            dependency_time = pd.to_datetime(
                group.loc[valid_mask, "available_at"], utc=True
            ).max()
            group.loc[valid_mask, "available_at"] = dependency_time
        group["stage"] = "processed"
        return group

    groups = [
        transform(group.copy())
        for _, group in result.groupby(keys, sort=True, dropna=False)
    ]
    if not groups:
        raise ValueError("Factor 预处理没有可处理的决策网格")
    combined = pd.concat(groups, ignore_index=True)
    extra_columns = [
        column for column in combined.columns if column not in FACTOR_COLUMNS
    ]
    processed = combined[[*FACTOR_COLUMNS, *extra_columns]]
    validate_factor_frame(processed)
    return processed.sort_values(
        ["decision_at", "factor_key", "instrument_id"]
    ).reset_index(drop=True)


def _process_unneutralized(result, config, keys):
    """向量化独立截面的去极值与标准化，保持原有状态和时间合同。"""
    valid = (
        result.status.astype(str).isin(
            [FactorStatus.VALID.value, FactorStatus.CONFIRMED_NO_EVENT.value]
        )
        & result.value.notna()
    )
    work = result[keys].copy()
    work["value"] = result.value.where(valid)
    identity = pd.MultiIndex.from_frame(work[keys])
    if config.winsorize_lower is not None:
        grouped = work.groupby(keys, sort=False, dropna=False).value
        lower = grouped.quantile(config.winsorize_lower).reindex(identity).to_numpy()
        upper = grouped.quantile(config.winsorize_upper).reindex(identity).to_numpy()
        work["value"] = work.value.clip(lower=lower, upper=upper)
    grouped = work.groupby(keys, sort=False, dropna=False).value
    method = config.normalization
    if method is FactorNormalization.RANK:
        work["value"] = grouped.rank(method="average", pct=True)
    elif method is FactorNormalization.ZSCORE:
        mean = grouped.transform("mean")
        scale = grouped.transform("std", ddof=0)
        work["value"] = (work.value - mean) / scale.where(scale > 0)
    elif method is FactorNormalization.ROBUST_ZSCORE:
        median = grouped.transform("median")
        deviations = work.assign(value=(work.value - median).abs())
        mad = deviations.groupby(keys, sort=False, dropna=False).value.transform(
            "median"
        )
        work["value"] = (work.value - median) / (1.4826 * mad.where(mad > 0))
    result.loc[valid, "value"] = work.loc[valid, "value"]
    result.loc[valid & result.value.isna(), "status"] = (
        FactorStatus.NOT_APPLICABLE.value
    )
    times = result[keys].copy()
    times["available_at"] = result.available_at.where(valid)
    latest = times.groupby(keys, sort=False, dropna=False).available_at.transform("max")
    result.loc[valid, "available_at"] = latest.loc[valid]
    result["stage"] = "processed"
    validate_factor_frame(result)
    return result.sort_values(
        ["decision_at", "factor_key", "instrument_id"]
    ).reset_index(drop=True)


def _neutralize(group, valid_mask, requested, config):
    """对单日完整样本最小二乘残差化，缺暴露及样本不足逐行保存原因。"""
    complete = group[requested].notna().all(axis=1)
    for column in set(requested) - {"industry"}:
        complete &= np.isfinite(pd.to_numeric(group[column], errors="raise"))
    missing = valid_mask & ~complete
    group.loc[missing, "value"] = np.nan
    group.loc[missing, "neutralization_status"] = "missing_exposure"
    selected = valid_mask & complete
    sample = group.loc[selected]
    if len(sample) < config.min_neutralization_obs:
        group.loc[selected, "value"] = np.nan
        group.loc[selected, "neutralization_status"] = "sample_insufficient"
        return
    blocks = [np.ones((len(sample), 1))]
    if "industry" in requested:
        blocks.append(
            pd.get_dummies(
                sample.industry.astype(str), drop_first=True, dtype=float
            ).to_numpy()
        )
    for column in [name for name in requested if name != "industry"]:
        numeric = sample[column].to_numpy(dtype=float)
        scale = numeric.std()
        if scale > 0:
            blocks.append(((numeric - numeric.mean()) / scale)[:, None])
    design = np.column_stack(blocks)
    if np.linalg.matrix_rank(design) >= len(sample):
        group.loc[selected, "value"] = np.nan
        group.loc[selected, "neutralization_status"] = "no_residual_degrees_of_freedom"
        return
    target = sample.value.to_numpy(dtype=float)
    residual = target - design @ np.linalg.lstsq(design, target, rcond=None)[0]
    if np.std(residual) <= 1e-12 * max(np.std(target), 1e-12):
        group.loc[selected, "value"] = np.nan
        group.loc[selected, "neutralization_status"] = "constant_residual"
        return
    group.loc[selected, "value"] = residual
    group.loc[selected, "neutralization_status"] = "neutralized"
