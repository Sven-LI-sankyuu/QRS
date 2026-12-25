"""构造显式标签合同并评价 Factor 的覆盖、相关性、分组与换手。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator

from qrs.data.assets.factor_frame import FactorStatus
from qrs.factor.definition.base import coerce_factor_frame, validate_input_frame

from .diagnostics import (
    cost_diagnostics,
    information_ratio,
    newey_west_tstat,
)

__all__ = [
    "FactorEvaluationConfig",
    "FactorEvaluationResult",
    "evaluate_factor",
    "newey_west_tstat",
]


class FactorEvaluationConfig(BaseModel):
    """冻结标签时钟、评价窗口和最小有效样本要求。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "2.0"] = Field(
        default="2.0", description="此项配置的合同版本，决定标签与统计语义。"
    )
    target: Literal["forward_return"] = Field(
        default="forward_return",
        description=("未来收益标签的目标类型，当前固定为 forward_return。"),
    )
    entry_price: Literal["next_close", "next_open"] = Field(
        default="next_close", description="标签起点使用下一可交易期开盘价或收盘价。"
    )
    entry_lag: int = Field(
        default=1, ge=1, le=20, description="从决策日到标签起点的交易日间隔，至少为1。"
    )
    horizons: list[int] = Field(
        default_factory=lambda: [1, 5, 20],
        description="分别评价的未来收益交易日跨度列表，必须非空且不重复。",
    )
    quantiles: int = Field(
        default=5,
        ge=2,
        le=20,
        description="横截面分组数量；新规格允许 null 关闭分组分析。",
    )
    min_assets: int = Field(
        default=5,
        ge=2,
        description=(
            "每期统计需要的最少共同有效资产数，未满足时保存无定义状态与原因。"
        ),
    )
    min_valid_periods: int = Field(
        default=1,
        ge=1,
        description="聚合统计要求的最少有效期数；不足时保存无定义状态。",
    )
    undefined_policy: Literal["reject", "report"] = Field(
        default="reject",
        description="有效相关期不足时拒绝，或保留完整目录并报告无定义原因",
    )
    interval_unit: Literal["session", "bar"] = Field(
        default="session", description="持有期、入场延迟及预热的计量单位"
    )
    periods_per_year: float = Field(
        default=252, gt=0, description="按输入频率冻结的年观测数；日内须显式声明"
    )
    cost_bps_grid: tuple[float, ...] = Field(
        default=(0.0, 5.0, 10.0, 20.0, 30.0),
        description="手续费与滑点合计的单边费率，单位基点，1基点等于0.0001",
    )

    @field_validator("cost_bps_grid")
    @classmethod
    def validate_costs(cls, value):
        """拒绝空、重复、负数和非有限成本。"""
        if (
            not value
            or len(set(value)) != len(value)
            or any(not np.isfinite(x) or x < 0 for x in value)
        ):
            raise ValueError("cost_bps_grid 必须为非空唯一有限非负费率")
        return value

    @field_validator("horizons")
    @classmethod
    def validate_horizons(cls, value: list[int]) -> list[int]:
        """要求未来收益窗口非空、唯一且为正整数。"""
        if not value or any(item < 1 for item in value):
            raise ValueError("horizons 必须包含正整数")
        if len(set(value)) != len(value):
            raise ValueError("horizons 不能重复")
        return sorted(value)


@dataclass(frozen=True)
class FactorEvaluationResult:
    """保存可写入 Run 工件的聚合指标和逐期明细。"""

    metrics: dict[str, Any]
    periods: pd.DataFrame
    quantile_returns: pd.DataFrame
    decay_profile: list[dict[str, Any]] = field(default_factory=list)


def _bar_available_at(normalized: pd.DataFrame) -> pd.Series:
    """返回标准 Bar 的真实时刻，简化夹具按纽约收盘生成。"""
    if "available_at" in normalized.columns:
        return pd.to_datetime(normalized["available_at"], utc=True, errors="raise")
    if "datetime" in normalized.columns:
        return pd.to_datetime(normalized["datetime"], utc=True, errors="raise")
    dates = pd.to_datetime(normalized["date"], errors="raise")
    return dates.dt.tz_localize("America/New_York") + pd.Timedelta(hours=16)


def screening_parameters(specification):
    """把统一入场规则的具名标签编译为已有批量统计内核的参数。"""
    if specification.screening_cost_bps_grid is None:
        raise ValueError("快捷筛选必须明确指定 screening_cost_bps_grid 费率网格")
    analyses = [a for a in specification.analyses if a.kind == "cross_sectional"]
    labels = specification.labels
    if len(analyses) != 1 or not labels:
        raise ValueError("筛选需要一项横截面分析及具名收益标签")
    a = analyses[0]
    if (
        a.stages != ["processed"]
        or a.correlation != "both"
        or a.direction != "positive"
        or a.quantiles is None
        or a.label_keys != [x.label_key for x in labels]
        or any(
            item.kind not in {"cross_sectional", "feature_relations"}
            for item in specification.analyses
        )
        or any(
            (x.entry_price, x.entry_lag) != (labels[0].entry_price, labels[0].entry_lag)
            or x.exit_price != x.entry_price.removeprefix("next_")
            for x in labels
        )
    ):
        raise ValueError("批量筛选要求统一入场延迟和同类起止价、处理后双相关与正向分组")
    return FactorEvaluationConfig(
        horizons=[x.horizon for x in labels],
        entry_price=labels[0].entry_price,
        entry_lag=labels[0].entry_lag,
        quantiles=a.quantiles,
        min_assets=a.min_assets,
        interval_unit=specification.interval_unit,
        periods_per_year=specification.periods_per_year or 252,
        min_valid_periods=max(1, a.min_valid_periods),
        undefined_policy="report" if not a.min_valid_periods else "reject",
        cost_bps_grid=specification.screening_cost_bps_grid,
    )


def _forward_returns(
    frames: dict[str, pd.DataFrame],
    config: FactorEvaluationConfig,
    delisting_returns: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """沿公共交易日网格构造标签，并将退市前最后收盘复合已知补偿收益。"""
    from qrs.factor.definition.specifications import ResearchEvaluationConfig

    if isinstance(config, ResearchEvaluationConfig):
        config = screening_parameters(config)
    parts: list[pd.DataFrame] = []
    price_column = "open" if config.entry_price == "next_open" else "close"
    if not frames:
        raise ValueError("Factor 评价没有输入品种")
    normalized_frames = {
        symbol: validate_input_frame(frame, symbol, ["date", price_column])
        for symbol, frame in frames.items()
    }
    calendar = pd.Index(
        sorted({day for frame in normalized_frames.values() for day in frame.date}),
        name="date",
    )
    events = delisting_returns
    if events is not None:
        if not {"symbol", "delisted_at", "delisting_return"}.issubset(events):
            raise ValueError("退市事件缺少symbol、delisted_at或delisting_return")
        if events.symbol.duplicated().any():
            raise ValueError("每个标的只允许一个退市事件")
        events = events.copy()
        events["delisted_at"] = pd.to_datetime(events.delisted_at).dt.date
    for symbol in frames:
        normalized = normalized_frames[symbol]
        prices = pd.to_numeric(normalized[price_column], errors="raise")
        if (prices <= 0).any() or np.isinf(prices).any():
            raise ValueError(f"Factor 评价输入 {symbol} 含非正{price_column}价格")
        instrument_id = (
            str(normalized["instrument_id"].iloc[0])
            if "instrument_id" in normalized.columns
            else symbol
        )
        available = (
            pd.Series(_bar_available_at(normalized).to_numpy(), index=normalized.date)
            .reindex(calendar)
            .reset_index(drop=True)
        )
        prices = (
            pd.Series(prices.to_numpy(), index=normalized.date)
            .reindex(calendar)
            .reset_index(drop=True)
        )
        dates = pd.Series(calendar)
        part = pd.DataFrame(
            {
                "date": dates,
                "instrument_id": instrument_id,
            }
        )
        entry = prices.shift(-config.entry_lag)
        for horizon in config.horizons:
            exit_offset = config.entry_lag + horizon
            exit_price = prices.shift(-exit_offset)
            part[f"forward_return_{horizon}"] = exit_price / entry - 1.0
            exit_available = available.shift(-exit_offset)
            entry_available = available.shift(-config.entry_lag)
            part[f"label_available_at_{horizon}"] = exit_available.where(
                exit_available.ge(entry_available), entry_available
            ).where(exit_available.notna() & entry_available.notna())
            part[f"label_entry_date_{horizon}"] = dates.shift(-config.entry_lag)
            part[f"label_exit_date_{horizon}"] = dates.shift(-exit_offset)
            part[f"delisting_injected_{horizon}"] = False
            event = (
                events.loc[events.symbol.isin([symbol, instrument_id.split(":")[-1]])]
                if events is not None
                else pd.DataFrame()
            )
            if not event.empty:
                row = event.iloc[0]
                event_date = row.delisted_at
                crossing = (
                    part[f"label_entry_date_{horizon}"].lt(event_date)
                    & part[f"label_exit_date_{horizon}"].ge(event_date)
                    & entry.notna()
                )
                if crossing.any():
                    loss = row.delisting_return
                    if pd.isna(loss) or not np.isfinite(loss) or loss < -1:
                        raise ValueError(f"{symbol} 退市补偿收益未知或非法")
                    previous = normalized.loc[normalized.date.lt(event_date)]
                    if previous.empty or "close" not in previous:
                        raise ValueError(f"{symbol} 退市前最后收盘缺失")
                    last_close = float(previous.close.iloc[-1])
                    if not np.isfinite(last_close) or last_close <= 0:
                        raise ValueError(f"{symbol} 退市前最后收盘非法或缺失")
                    part.loc[crossing, f"forward_return_{horizon}"] = (
                        last_close / entry.loc[crossing] * (1 + loss) - 1
                    )
                    maturity = (
                        pd.Timestamp(row.available_at)
                        if "available_at" in row and pd.notna(row.available_at)
                        else pd.Timestamp(event_date).tz_localize("America/New_York")
                        + pd.Timedelta(hours=16)
                    )
                    if maturity.tzinfo is None:
                        raise ValueError("退市补偿可用时间必须包含时区")
                    part.loc[crossing, f"label_available_at_{horizon}"] = (
                        maturity.tz_convert("UTC")
                    )
                    part.loc[crossing, f"label_exit_date_{horizon}"] = event_date
                    part.loc[crossing, f"delisting_injected_{horizon}"] = True
                after_event = part[f"label_entry_date_{horizon}"].ge(event_date)
                part.loc[after_event, f"forward_return_{horizon}"] = np.nan
                part.loc[after_event, f"label_available_at_{horizon}"] = pd.NaT
        parts.append(part)
    if not parts:
        raise ValueError("Factor 评价没有输入品种")
    labels = pd.concat(parts, ignore_index=True)
    if labels.duplicated(["date", "instrument_id"]).any():
        raise ValueError("Factor 标签网格存在重复键")
    dates = sorted(labels["date"].unique())
    instruments = sorted(labels["instrument_id"].astype(str).unique())
    expected = pd.MultiIndex.from_product(
        [dates, instruments], names=["date", "instrument_id"]
    ).to_frame(index=False)
    return expected.merge(
        labels,
        on=["date", "instrument_id"],
        how="left",
        validate="one_to_one",
    )


def _safe_mean(values: pd.Series) -> float | None:
    """返回有限值均值，无有效样本时返回空。"""
    numeric = pd.to_numeric(values, errors="raise")
    valid = numeric.replace([np.inf, -np.inf], np.nan).dropna()
    return float(valid.mean()) if not valid.empty else None


def _top_quantile_turnover(groups: list[set[str]]) -> float | None:
    """计算相邻调仓期等权最高分组的平均单边换手。"""
    if len(groups) < 2:
        return None
    values: list[float] = []
    for previous, current in zip(groups, groups[1:], strict=False):
        names = previous | current
        previous_weight = 1.0 / len(previous) if previous else 0.0
        current_weight = 1.0 / len(current) if current else 0.0
        turnover = 0.5 * sum(
            abs(
                (current_weight if symbol in current else 0.0)
                - (previous_weight if symbol in previous else 0.0)
            )
            for symbol in names
        )
        values.append(turnover)
    return float(np.mean(values))


def _undefined_reason(valid: pd.DataFrame, label: str, min_assets: int) -> str | None:
    """解释一个截面无法计算相关性的具体原因。"""
    if len(valid) < min_assets:
        return "sample_insufficient"
    if valid["value"].nunique(dropna=True) < 2:
        return "constant_factor"
    if valid[label].nunique(dropna=True) < 2:
        return "constant_label"
    return None


def evaluate_factor(
    values: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    config: FactorEvaluationConfig | None = None,
    *,
    delisting_returns: pd.DataFrame | None = None,
    labels: pd.DataFrame | None = None,
) -> FactorEvaluationResult:
    """在完整资产时间网格上评价一个局部输出并保留缺失原因。"""
    parsed = config or FactorEvaluationConfig()
    normalized = coerce_factor_frame(values)
    output_keys = normalized["output_key"].dropna().astype(str).unique().tolist()
    if len(output_keys) != 1:
        raise ValueError("一次 Factor 评价必须且只能包含一个 output_key")
    factor_ids = normalized["factor_id"].dropna().astype(str).unique().tolist()
    if len(factor_ids) != 1:
        raise ValueError("一次 Factor 评价必须且只能包含一个 factor_id")
    if normalized.duplicated(["decision_at", "instrument_id", "output_key"]).any():
        raise ValueError("Factor 评价输入存在重复决策键")
    labels = (
        _forward_returns(frames, parsed, delisting_returns)
        if labels is None
        else labels
    )
    value_columns = [
        "date",
        "instrument_id",
        "value",
        "status",
        "available_at",
        "decision_at",
    ]
    merged = labels.merge(
        normalized[value_columns],
        on=["date", "instrument_id"],
        how="left",
        validate="one_to_one",
    )
    from .scope import with_membership

    merged = with_membership(merged, frames)
    expected_grid_count = int(merged._eligible.sum())
    if not expected_grid_count:
        raise ValueError("评价区间无合格证券")
    visible = (
        merged["status"]
        .astype(str)
        .isin([FactorStatus.VALID.value, FactorStatus.CONFIRMED_NO_EVENT.value])
        & merged["value"].notna()
    )
    visible &= pd.to_datetime(merged["available_at"], utc=True) <= pd.to_datetime(
        merged["decision_at"], utc=True
    )
    visible &= merged._eligible
    raw_valid_count = int(visible.sum())
    status_counts = {
        str(key): int(value)
        for key, value in merged["status"]
        .fillna("input_missing")
        .value_counts()
        .items()
    }
    period_rows: list[dict[str, object]] = []
    quantile_rows: list[dict[str, object]] = []
    horizon_metrics: dict[str, object] = {}
    decay_profile = []
    any_valid_periods = 0
    for horizon in parsed.horizons:
        label = f"forward_return_{horizon}"
        label_available = f"label_available_at_{horizon}"
        label_valid_mask = (
            merged._eligible & merged[label].notna() & merged[label_available].notna()
        )
        evaluable_mask = visible & label_valid_mask
        from .dense_evaluation import period_statistics

        new_periods, new_quantiles, portfolio, top_groups, valid_period_count = (
            period_statistics(
                merged, visible, label_valid_mask, horizon, parsed, output_keys[0]
            )
        )
        period_rows.extend(new_periods)
        quantile_rows.extend(new_quantiles)
        if (
            valid_period_count < parsed.min_valid_periods
            and parsed.undefined_policy == "reject"
        ):
            raise ValueError(
                f"Factor {output_keys[0]} 在 horizon={horizon} 只有 "
                f"{valid_period_count} 个有效相关期，少于 {parsed.min_valid_periods}"
            )
        any_valid_periods += valid_period_count
        periods = pd.DataFrame(period_rows)
        horizon_periods = periods.loc[periods["horizon"] == horizon]
        quantile_returns = pd.DataFrame(quantile_rows)
        horizon_quantiles = (
            quantile_returns.loc[quantile_returns["horizon"] == horizon]
            if not quantile_returns.empty
            else pd.DataFrame()
        )
        spread: float | None = None
        if not horizon_quantiles.empty:
            average_by_quantile = horizon_quantiles.groupby("quantile")[
                "mean_return"
            ].mean()
            if 1 in average_by_quantile and parsed.quantiles in average_by_quantile:
                spread = float(
                    average_by_quantile[parsed.quantiles] - average_by_quantile[1]
                )
        horizon_metrics[str(horizon)] = {
            "correlation_status": "defined"
            if valid_period_count >= parsed.min_valid_periods
            else "insufficient_valid_periods",
            "period_count": valid_period_count,
            "grid_period_count": int(horizon_periods["date"].nunique()),
            "mean_ic": _safe_mean(horizon_periods["ic"]),
            "mean_rank_ic": _safe_mean(horizon_periods["rank_ic"]),
            "raw_valid_count": raw_valid_count,
            "label_valid_count": int(label_valid_mask.sum()),
            "evaluable_count": int(evaluable_mask.sum()),
            "expected_grid_count": expected_grid_count,
            "mean_coverage": raw_valid_count / expected_grid_count,
            "raw_coverage": raw_valid_count / expected_grid_count,
            "label_coverage": float(label_valid_mask.sum() / expected_grid_count),
            "evaluable_coverage": float(evaluable_mask.sum() / expected_grid_count),
            "top_minus_bottom_return": spread,
            "top_quantile_turnover": _top_quantile_turnover(top_groups),
            "delisting_injected_count": int(
                merged[f"delisting_injected_{horizon}"].fillna(False).sum()
            ),
        }
        diagnostics = horizon_metrics[str(horizon)]
        for column in ("ic", "rank_ic"):
            tstat, pvalue = newey_west_tstat(
                horizon_periods[column], max(horizon - 1, 1)
            )
            diagnostics[f"{column}_nw_tstat"], diagnostics[f"{column}_nw_pvalue"] = (
                tstat,
                pvalue,
            )
            diagnostics[f"{column}_ir"] = information_ratio(horizon_periods[column])
        tstat, pvalue = newey_west_tstat(
            portfolio.long_short_return, max(horizon - 1, 1)
        )
        diagnostics["long_short_nw_tstat"], diagnostics["long_short_nw_pvalue"] = (
            tstat,
            pvalue,
        )
        diagnostics.update(
            cost_diagnostics(
                portfolio,
                horizon,
                parsed.cost_bps_grid,
                periods_per_year=parsed.periods_per_year,
            )
        )
        decay_profile.append(
            {
                "horizon": horizon,
                **{
                    key: diagnostics.get(key)
                    for key in (
                        "mean_ic",
                        "ic_ir",
                        "ic_nw_tstat",
                        "mean_rank_ic",
                        "rank_ic_ir",
                        "rank_ic_nw_tstat",
                    )
                },
            }
        )
    if any_valid_periods == 0 and parsed.undefined_policy == "reject":
        raise ValueError(f"Factor {output_keys[0]} 没有可评价样本")
    half_life = _ic_half_life(decay_profile)
    for row in decay_profile:
        row["ic_half_life_days"] = (
            half_life if parsed.interval_unit == "session" else None
        )
        row["ic_half_life_bars"] = half_life if parsed.interval_unit == "bar" else None
    period_frame = pd.DataFrame(period_rows)
    for column in ("ic", "rank_ic"):
        period_frame[column] = pd.to_numeric(
            period_frame[column], errors="raise"
        ).astype("float64")
    period_frame["label_mature_at"] = pd.to_datetime(
        period_frame.label_mature_at, utc=True
    )
    quantile_frame = pd.DataFrame(
        quantile_rows,
        columns=[
            "date",
            "output_key",
            "horizon",
            "quantile",
            "mean_return",
            "asset_count",
            "holding_count",
            "turnover",
        ],
    )
    quantile_frame["mean_return"] = pd.to_numeric(
        quantile_frame.mean_return, errors="raise"
    ).astype("float64")
    return FactorEvaluationResult(
        metrics={
            "schema_version": "2.0",
            "factor_id": factor_ids[0],
            "output_key": output_keys[0],
            "label": {
                "target": parsed.target,
                "entry_price": parsed.entry_price,
                "entry_lag": parsed.entry_lag,
                "horizons": parsed.horizons,
                "maturity_rule": "exit_bar_available_at",
                "interval_unit": parsed.interval_unit,
                "periods_per_year": parsed.periods_per_year,
            },
            "quantiles": parsed.quantiles,
            "min_assets": parsed.min_assets,
            "min_valid_periods": parsed.min_valid_periods,
            "coverage": {
                "expected_grid_count": expected_grid_count,
                "raw_valid_count": raw_valid_count,
                "status_counts": status_counts,
            },
            "horizons": horizon_metrics,
            "decay_profile": decay_profile,
        },
        periods=period_frame,
        quantile_returns=quantile_frame,
        decay_profile=decay_profile,
    )


def _ic_half_life(profile: list[dict]) -> float | None:
    """以首个持有期为锚点，线性插值同号IC首次降至一半的跨度。"""
    valid = [row for row in profile if row["mean_ic"] is not None]
    if len(valid) < 2 or abs(valid[0]["mean_ic"]) < 1e-15:
        return None
    base = valid[0]
    previous_horizon, previous_ratio = base["horizon"], 1.0
    for row in valid[1:]:
        ratio = row["mean_ic"] / base["mean_ic"]
        if ratio <= 0.5:
            crossing = previous_horizon + (previous_ratio - 0.5) / (
                previous_ratio - ratio
            ) * (row["horizon"] - previous_horizon)
            return float(crossing - base["horizon"])
        previous_horizon, previous_ratio = row["horizon"], ratio
    return None
