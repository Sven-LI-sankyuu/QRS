"""按公共评价规格解释策略实际输出，生成带完整维度的数值与预测结果。

评价使用冻结资产交易网格，逐阶段和标签保留覆盖、无定义原因及分段；
失败条件作为诊断返回给运行编排，已有结果可以随失败 Run 保存。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations_with_replacement
from typing import Any, cast

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from qrs.data.assets.contracts import DatasetRef
from qrs.data.research.input import frame_contract, research_calendar
from qrs.experiment.definition.contracts import EvaluationConfig
from qrs.factor.definition.specifications import (
    CrossSectionalAnalysis,
    EventPathAnalysis,
    FeatureRelationsAnalysis,
    ResearchEvaluationConfig,
    ReturnLabel,
    Stage,
    StaticComparisonAnalysis,
)
from qrs.factor.evaluation.metric import ResearchMetric


@dataclass
class DeclaredEvaluationResult:
    """聚合公共指标、分页明细及硬性样本失败诊断。"""

    results: list[dict[str, Any]] = field(default_factory=list)
    periods: list[dict[str, Any]] = field(default_factory=list)
    quantiles: list[dict[str, Any]] = field(default_factory=list)
    relations: list[dict[str, Any]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    quality: list[dict[str, Any]] = field(default_factory=list)
    exclusions: list[dict[str, Any]] = field(default_factory=list)
    quality_series: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    persistence: list[dict[str, Any]] = field(default_factory=list)
    event_benchmarks: list[dict[str, Any]] = field(default_factory=list)


def _bar_keys(series):
    """日线保持日期键，日内保留完整 UTC 时刻。"""
    dates = pd.to_datetime(series)
    return (
        dates.map(lambda at: at.isoformat())
        if dates.dt.tz is not None
        else dates.dt.strftime("%Y-%m-%d")
    )


def _grid(frames: dict[str, pd.DataFrame], data: DatasetRef | None) -> pd.DataFrame:
    """从冻结区间和资产清单构造完整交易网格，包含整日缺行情。"""
    dates = pd.concat([frame["date"] for frame in frames.values()])
    start = data.start if data is not None else pd.Timestamp(dates.min()).date()
    end = (
        pd.Timestamp(data.end_exclusive) - pd.Timedelta(days=1)
        if data is not None
        else pd.Timestamp(dates.max())
    )
    calendar = research_calendar(
        (frame_contract(frames) or {}).get("calendar", "XNYS"), start=start, end=end
    )
    sessions = calendar.sessions_in_range(start, end)
    identifiers = [
        str(frame["instrument_id"].iloc[0]) if "instrument_id" in frame else symbol
        for symbol, frame in frames.items()
    ]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("评价网格的资产身份重复")
    keys = [item.date().isoformat() for item in sessions]
    contract = frame_contract(frames) or {}
    if contract.get("frequency") == "10m":
        # 时点面板已依据交易日历补全所有原生十分钟格。
        keys = sorted(_bar_keys(dates).unique())
    if contract.get("calendar") == "24/7" and contract.get("frequency") != "1d":
        from qrs.data.quality.continuous_grid import STEPS, continuous_starts

        if data is None:
            raise ValueError("日内评价要求完整冻结数据范围")
        frequency = contract["frequency"]
        keys = [
            at.isoformat()
            for at in continuous_starts(data.start, data.end_exclusive, frequency)
            + STEPS[frequency]
        ]
    return pd.MultiIndex.from_product(
        [keys, identifiers],
        names=["date", "instrument_id"],
    ).to_frame(index=False)


def _labels(
    frames: dict[str, pd.DataFrame],
    grid: pd.DataFrame,
    label: ReturnLabel,
    calendar_name: str = "XNYS",
) -> pd.DataFrame:
    """按交易网格定位价格，标签成熟时刻覆盖起止实际依赖。"""
    parts: list[pd.DataFrame] = []
    contract = frame_contract(frames) or {}
    calendar = (
        None
        if calendar_name == "24/7"
        else xcals.get_calendar(
            calendar_name, start=grid.date.min(), end=grid.date.max()
        )
    )
    if (
        calendar_name == "24/7"
        and label.entry_price == "next_open"
        and label.entry_lag < 2
    ):
        raise ValueError("全天收盘后一秒决策须在至少第二根后续bar开盘生效")

    def boundary(day):
        """从冻结合同转换标签边界，完整bar键表示收盘。"""
        if calendar is not None:
            return (
                calendar.session_open(day)
                if label.entry_price == "next_open"
                else calendar.session_close(day)
            )
        from qrs.data.quality.continuous_grid import STEPS

        stamp = pd.Timestamp(day)
        stamp = (
            stamp.tz_localize("UTC")
            if stamp.tzinfo is None
            else stamp.tz_convert("UTC")
        )
        close = stamp + pd.Timedelta(days=1) if contract["frequency"] == "1d" else stamp
        return (
            close - STEPS[contract["frequency"]]
            if label.entry_price == "next_open"
            else close
        )

    column = label.exit_price
    for symbol, frame in frames.items():
        identifier = (
            str(frame["instrument_id"].iloc[0]) if "instrument_id" in frame else symbol
        )
        source = frame.copy()
        source["date"] = _bar_keys(source["date"])
        if source["date"].duplicated().any():
            raise ValueError(f"标签输入 {symbol} 存在重复日期")
        source = source.set_index("date").reindex(
            grid.loc[grid["instrument_id"].eq(identifier), "date"]
        )
        if not {"datetime", "available_at"} <= set(source):
            raise ValueError(f"新标签输入 {symbol} 缺少 Bar 时间或实际 available_at")
        available = pd.to_datetime(
            source["available_at"],
            utc=True,
        )
        observed = pd.to_datetime(source["datetime"], utc=True)
        if (available < observed).any():
            raise ValueError("标签输入的实际可用时间早于 Bar 观察时间")
        prices = pd.to_numeric(source[column], errors="raise")
        if (prices.dropna() <= 0).any() or np.isinf(prices).any():
            raise ValueError(f"标签输入 {symbol} 含非法价格")
        entry = pd.to_numeric(
            source[label.entry_price.removeprefix("next_")], errors="raise"
        ).shift(-label.entry_lag)
        if (entry.dropna() <= 0).any() or np.isinf(entry).any():
            raise ValueError("收益标签入场价格非法")
        exit_offset = label.entry_lag + label.horizon
        exit_prices = prices.shift(-exit_offset)
        dependencies = pd.concat(
            [available.shift(-label.entry_lag), available.shift(-exit_offset)], axis=1
        )
        mature = dependencies.max(axis=1).where(dependencies.notna().all(axis=1))
        part = pd.DataFrame(
            {
                "date": source.index,
                "instrument_id": identifier,
                "label_value": (exit_prices / entry - 1).to_numpy(),
                "label_mature_at": mature.to_numpy(),
                "label_entry_at": [boundary(day) for day in source.index],
            }
        )
        part["label_entry_at"] = part["label_entry_at"].shift(-label.entry_lag)
        parts.append(part)
    return pd.concat(parts, ignore_index=True)


def _visible(values: pd.DataFrame, grid: pd.DataFrame) -> pd.DataFrame:
    """补回未产生数值的格子，并拒绝尚不可见的数据参与评价。"""
    values = values.copy()
    values["date"] = _bar_keys(values["date"])
    if values.duplicated(["date", "instrument_id"]).any():
        raise ValueError("单输出单阶段的数值网格存在重复键")
    merged = grid.merge(
        values, on=["date", "instrument_id"], how="left", validate="one_to_one"
    )
    eligible = merged._eligible & merged["status"].isin(["valid", "confirmed_no_event"])
    eligible &= merged["value"].notna()
    eligible &= pd.to_datetime(merged["available_at"], utc=True) <= pd.to_datetime(
        merged["decision_at"], utc=True
    )
    merged["value"] = merged["value"].where(eligible)
    merged["status"] = merged["status"].fillna("input_missing")
    return merged


def _segments(frame: pd.DataFrame, evaluation: EvaluationConfig | None) -> pd.Series:
    """统一排除训练和验证的跨界标签，并给数值行分段。"""
    dates = pd.to_datetime(frame["date"], utc=True)
    result = pd.Series("all", index=frame.index)
    if evaluation is None:
        return result
    training = pd.Timestamp(evaluation.training_end_exclusive, tz="UTC")
    validation = pd.Timestamp(evaluation.validation_end_exclusive, tz="UTC")
    result.loc[dates < training] = "training"
    result.loc[(dates >= training) & (dates < validation)] = "validation"
    result.loc[dates >= validation] = "final_observation"
    if "label_mature_at" in frame:
        mature = pd.to_datetime(frame["label_mature_at"], utc=True)
        cross = ((dates < training) & (mature >= training)) | (
            (dates >= training) & (dates < validation) & (mature >= validation)
        )
        result.loc[cross] = "excluded_boundary"
    return result


def _metric(result: DeclaredEvaluationResult, **values: Any) -> None:
    """经公共模型校验后保存指标，禁止有限值与状态相互矛盾。"""
    result.results.append(ResearchMetric.model_validate(values).model_dump(mode="json"))


def _predict(
    result: DeclaredEvaluationResult,
    frame: pd.DataFrame,
    *,
    output: str,
    stage: str,
    label: ReturnLabel,
    analysis: CrossSectionalAnalysis,
    method: str = "cross_sectional",
) -> None:
    """逐期计算相关和分组，各分段汇总只消费相应有效期。"""
    selected = frame.loc[frame["segment"].ne("excluded_boundary")]
    period_start = len(result.periods)
    stride = label.horizon + int(
        label.entry_price == "next_open" and label.exit_price == "close"
    )
    previous = {}
    for (segment, day), group in selected.groupby(["segment", "date"], sort=True):
        group = group.loc[group._eligible]
        if group.empty:
            continue
        signal = group.dropna(subset=["value"])
        valid = signal.dropna(subset=["label_value", "label_mature_at"])
        reason = (
            "sample_insufficient"
            if len(valid) < analysis.min_assets
            else "constant_factor"
            if valid["value"].nunique() < 2
            else "constant_label"
            if valid["label_value"].nunique() < 2
            else None
        )
        ic = rank_ic = None
        if reason is None:
            if analysis.correlation in {"pearson", "both"}:
                ic = float(valid["value"].corr(valid["label_value"]))
        groups = analysis.quantiles
        group_reason = "not_declared" if groups is None else None
        binned: pd.Series | None = None
        if groups is not None:
            if len(signal) < max(analysis.min_assets, groups):
                group_reason = "sample_insufficient"
            elif signal["value"].nunique() < groups:
                group_reason = "ties_insufficient"
            else:
                try:
                    binned = pd.qcut(signal["value"], groups, labels=False) + 1
                except ValueError:
                    group_reason = "ties_insufficient"
        if binned is not None:
            if binned.nunique() != groups:
                binned = None
                group_reason = "ties_insufficient"
        if reason is None and analysis.correlation in {"spearman", "both"}:
            from qrs.factor.evaluation.alphalens import alphalens_period

            rank_ic, _ = alphalens_period(valid)
        slot = (segment, (len(result.periods) - period_start) % stride)
        prior = previous.pop(slot, {})
        if binned is not None:
            previous[slot] = {
                int(q): set(m.instrument_id) for q, m in signal.groupby(binned)
            }
            if len(signal) != len(valid):
                group_reason = "incomplete_labels"
                binned = None
        if binned is not None:
            from qrs.factor.evaluation.alphalens import alphalens_period

            _, means = alphalens_period(valid, groups=binned)
            for quantile, members in valid.groupby(binned):
                before = prior.get(int(quantile))
                now = previous[slot][int(quantile)]
                result.quantiles.append(
                    {
                        "date": day,
                        "output_key": output,
                        "stage": stage,
                        "label_key": label.label_key,
                        "segment": segment,
                        "method": method,
                        "horizon": label.horizon,
                        "quantile": int(quantile),
                        "mean_return": float(
                            means.xs(int(quantile), level="factor_quantile")["1D"].iloc[
                                0
                            ]
                        ),
                        "asset_count": len(members),
                        "turnover": 2
                        * (1 - len(before & now) / max(len(before), len(now)))
                        if before
                        else None,
                    }
                )
        count = len(group)
        result.periods.append(
            {
                "date": day,
                "output_key": output,
                "stage": stage,
                "label_key": label.label_key,
                "segment": segment,
                "method": method,
                "horizon": label.horizon,
                "expected_asset_count": count,
                "raw_valid_count": int(group["value"].notna().sum()),
                "label_valid_count": int(group["label_value"].notna().sum()),
                "evaluable_count": len(valid),
                "raw_coverage": float(group["value"].notna().sum() / count),
                "label_coverage": float(group["label_value"].notna().sum() / count),
                "evaluable_coverage": len(valid) / count,
                "ic": ic,
                "rank_ic": rank_ic,
                "correlation_status": reason or "defined",
                "quantile_status": group_reason or "defined",
                "label_mature_at": valid["label_mature_at"].max()
                if len(valid)
                else pd.NaT,
            }
        )
    _summarize_periods(result, period_start, output, stage, label, analysis, method)


def _summarize_periods(result, period_start, output, stage, label, analysis, method):
    """批量网格与逐期评价共享同一套具名统计和样本门槛。"""
    periods = pd.DataFrame(result.periods[period_start:])
    if periods.empty:
        result.failures.append(f"{output}/{stage}/{label.label_key} 没有评价期")
        return
    for segment, rows in periods.groupby("segment", sort=True):
        for column, name in [("ic", "mean_ic"), ("rank_ic", "mean_rank_ic")]:
            if analysis.correlation == "pearson" and column == "rank_ic":
                continue
            if analysis.correlation == "spearman" and column == "ic":
                continue
            defined = pd.to_numeric(rows[column], errors="raise").dropna()
            value = float(defined.mean()) if len(defined) else None
            _metric(
                result,
                output_key=output,
                stage=stage,
                label_key=label.label_key,
                segment=segment,
                method=method,
                metric=name,
                value=value,
                unit="correlation",
                status="defined" if value is not None else "undefined",
                reason=None if value is not None else "no_defined_periods",
                sample_count=len(defined),
                sample_total=len(rows),
                sample_unit="periods",
            )
            for statistic, numeric, unit in [
                (
                    "std_" + column,
                    float(defined.std(ddof=1)) if len(defined) > 1 else None,
                    "correlation",
                ),
                (
                    "direction_consistency_" + column,
                    float(
                        (
                            (defined > 0)
                            if analysis.direction == "positive"
                            else (defined < 0)
                        ).mean()
                    )
                    if len(defined)
                    else None,
                    "ratio",
                ),
            ]:
                _metric(
                    result,
                    output_key=output,
                    stage=stage,
                    label_key=label.label_key,
                    segment=segment,
                    method=method,
                    metric=statistic,
                    value=numeric,
                    unit=unit,
                    status="defined" if numeric is not None else "undefined",
                    reason=None if numeric is not None else "sample_insufficient",
                    sample_count=len(defined),
                    sample_total=len(rows),
                    sample_unit="periods",
                )
            if len(defined) < analysis.min_valid_periods:
                result.failures.append(
                    f"{output}/{stage}/{label.label_key}/{str(segment)}/{name} "
                    f"有效期数 "
                    f"{len(defined)} < {analysis.min_valid_periods}"
                )
        if analysis.quantiles is not None:
            quantile_rows = pd.DataFrame(
                [
                    item
                    for item in result.quantiles
                    if item["output_key"] == output
                    and item["stage"] == stage
                    and item["label_key"] == label.label_key
                    and item["segment"] == segment
                    and item["method"] == method
                ]
            )
            spread = pd.Series(dtype=float)
            if not quantile_rows.empty:
                wide = quantile_rows.pivot(
                    index="date", columns="quantile", values="mean_return"
                )
                spread = (wide[analysis.quantiles] - wide[1]).dropna()
            value = float(spread.mean()) if len(spread) else None
            _metric(
                result,
                output_key=output,
                stage=stage,
                label_key=label.label_key,
                segment=segment,
                method=method,
                metric="top_minus_bottom_return",
                value=value,
                unit="decimal_return",
                status="defined" if value is not None else "undefined",
                reason=None if value is not None else "no_defined_groups",
                sample_count=len(spread),
                sample_total=len(rows),
                sample_unit="periods",
            )
            if len(spread) < analysis.min_valid_periods:
                result.failures.append(
                    f"{output}/{stage}/{label.label_key}/{str(segment)}/"
                    f"分组有效期数 {len(spread)} < {analysis.min_valid_periods}"
                )


def _screened_prediction(result, screened, analysis, labels):
    """按冻结输出与具名标签装配批量内核的结果，不重复拟合或计算相关。"""
    periods, groups = screened
    for output in analysis.output_keys:
        for key in analysis.label_keys:
            label = labels[key]
            common = dict(
                stage="processed",
                label_key=key,
                segment="all",
                method="cross_sectional",
            )
            start = len(result.periods)
            q = groups.loc[
                groups.output_key.eq(output) & groups.horizon.eq(label.horizon)
            ].copy()
            q["date"] = _bar_keys(q.date)
            valid_dates = set(
                q.loc[q.mean_return.notna()]
                .groupby("date")
                .size()
                .loc[lambda n: n.eq(analysis.quantiles)]
                .index
            )
            result.quantiles.extend(
                q.loc[q.date.isin(valid_dates)]
                .drop(columns="holding_count")
                .assign(**common)
                .to_dict("records")
            )
            p = periods.loc[
                periods.output_key.eq(output) & periods.horizon.eq(label.horizon)
            ].copy()
            p["date"] = _bar_keys(p.date)
            p["quantile_status"] = np.where(
                p.date.isin(valid_dates), "defined", "incomplete_groups"
            )
            result.periods.extend(p.assign(**common).to_dict("records"))
            _summarize_periods(
                result, start, output, "processed", label, analysis, "cross_sectional"
            )


def evaluate_declared(
    values: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    specification: ResearchEvaluationConfig,
    evaluation: EvaluationConfig | None,
    data: DatasetRef | None = None,
    *,
    screened: tuple[pd.DataFrame, pd.DataFrame] | None = None,
) -> DeclaredEvaluationResult:
    """以实际策略值执行已声明的质量、预测、关系与静态对照。"""
    if (specification.screening_cost_bps_grid is None) != (screened is None):
        raise ValueError("候选筛选只接受冻结时点面板生成的完整逐期统计")
    result = DeclaredEvaluationResult()
    from .scope import with_membership

    grid = with_membership(_grid(frames, data), frames)
    states = specification.market_states
    if set(states) - set(grid.date):
        raise ValueError("市场状态超出冻结网格")
    outputs: dict[tuple[str, str], pd.DataFrame] = {}
    for (output, stage), rows in values.groupby(["output_key", "stage"], sort=True):
        frame = _visible(rows, grid)
        frame["segment"] = _segments(frame, evaluation)
        outputs[(str(output), str(stage))] = frame
        for (segment, day), cells in frame.groupby(["segment", "date"], sort=True):
            count = int(cells["value"].notna().sum())
            total = int(cells._eligible.sum())
            result.quality_series.append(
                {
                    "output_key": str(output),
                    "stage": str(stage),
                    "segment": str(segment),
                    "date": str(day),
                    "member_count": int(cells._member.sum()),
                    "suspended_count": int((cells._member & ~cells._eligible).sum()),
                    **(
                        {"value_coverage": count / total}
                        if total
                        else {"reason": "no_eligible_assets"}
                    ),
                    "valid_count": count,
                    "sample_total": total,
                }
            )
        for segment, selected in frame.groupby("segment", sort=True):
            if states:
                for day, first in selected.groupby("date").decision_at.min().items():
                    if day in states and (
                        pd.isna(first) or states[day].available_at > pd.Timestamp(first)
                    ):
                        raise ValueError(f"{day} 市场状态晚于决策或缺决策时间")
            lags = {x.horizon for x in specification.labels}
            if lags and any(
                a.kind == "cross_sectional"
                and output in a.output_keys
                and stage in a.stages
                for a in specification.analyses
            ):
                panel = (
                    selected.pivot(
                        index="date", columns="instrument_id", values="value"
                    )
                    .sort_index()
                    .astype(float)
                )
                for lag in sorted(lags):
                    past = panel.shift(lag)
                    overlap = (panel.notna() & past.notna()).sum(axis=1)
                    corr = panel.corrwith(past, axis=1)
                    result.persistence.append(
                        dict(
                            output_key=output,
                            stage=stage,
                            segment=segment,
                            lag=lag,
                            overlap_count=int(overlap.sum()),
                            period_total=len(panel),
                            valid_periods=int(corr.count()),
                            mean=float(corr.mean()) if corr.count() else None,
                        )
                    )
            total = int(selected._eligible.sum())
            count = int(selected["value"].notna().sum())
            numeric = selected["value"].dropna()
            result.quality.append(
                {
                    "output_key": str(output),
                    "stage": str(stage),
                    "segment": str(segment),
                    "sample_total": total,
                    "valid_count": count,
                    "status_counts": {
                        str(key): int(value)
                        for key, value in selected["status"].value_counts().items()
                    },
                    "value_min": float(numeric.min()) if len(numeric) else None,
                    "value_max": float(numeric.max()) if len(numeric) else None,
                    "value_mean": float(numeric.mean()) if len(numeric) else None,
                    "update_count": int(
                        selected.sort_values(["instrument_id", "date"])
                        .groupby("instrument_id")["value"]
                        .diff()
                        .ne(0)
                        .where(selected["value"].notna(), False)
                        .sum()
                    ),
                }
            )
            _metric(
                result,
                output_key=output,
                stage=stage,
                label_key=None,
                segment=segment,
                method="numeric_quality",
                metric="value_coverage",
                value=count / total if total else None,
                unit="ratio",
                status="defined" if total else "undefined",
                reason=None if total else "no_eligible_assets",
                sample_count=count,
                sample_total=total,
                sample_unit="asset_time_cells",
            )
    labels = {item.label_key: item for item in specification.labels}
    if (
        screened is None
        and data is not None
        and any(
            item.price_adjustment != data.price_adjustment for item in labels.values()
        )
    ):
        raise ValueError("收益标签与主行情价格口径不一致")
    label_frames = {
        key: _labels(
            frames, grid, item, (frame_contract(frames) or {}).get("calendar", "XNYS")
        )
        for key, item in labels.items()
        if screened is None
    }
    for analysis in specification.analyses:
        if isinstance(analysis, EventPathAnalysis):
            for output in analysis.output_keys:
                for stage in analysis.stages:
                    for key in analysis.label_keys:
                        merged = outputs[(output, stage)].merge(
                            label_frames[key],
                            on=["date", "instrument_id"],
                            validate="one_to_one",
                        )
                        _event_predict(
                            result,
                            merged,
                            frames,
                            grid,
                            output,
                            stage,
                            labels[key],
                            analysis,
                            evaluation,
                        )
        elif isinstance(analysis, CrossSectionalAnalysis):
            if screened is not None:
                _screened_prediction(result, screened, analysis, labels)
                continue
            for output in analysis.output_keys:
                for stage in analysis.stages:
                    for key in analysis.label_keys:
                        merged = outputs[(output, stage)].merge(
                            label_frames[key],
                            on=["date", "instrument_id"],
                            validate="one_to_one",
                        )
                        # 跨界标签只屏蔽收益，不能用未来成熟情况重排当日成员。
                        cross = _segments(merged, evaluation).eq("excluded_boundary")
                        merged.loc[cross, "label_value"] = np.nan
                        merged.loc[cross, "label_mature_at"] = pd.NaT
                        timely = pd.to_datetime(
                            merged["decision_at"], utc=True
                        ) < pd.to_datetime(merged["label_entry_at"], utc=True)
                        merged["value"] = merged["value"].where(
                            timely | merged.label_entry_at.isna()
                        )
                        result.exclusions.append(
                            {
                                "output_key": output,
                                "stage": stage,
                                "label_key": key,
                                "boundary_excluded_cells": int(cross.sum()),
                                "decision_after_entry_cells": int(
                                    (~timely & merged["label_entry_at"].notna()).sum()
                                ),
                            }
                        )
                        _predict(
                            result,
                            merged,
                            output=output,
                            stage=stage,
                            label=labels[key],
                            analysis=analysis,
                        )
        elif isinstance(analysis, FeatureRelationsAnalysis):
            _relations(result, outputs, analysis)
        elif isinstance(analysis, StaticComparisonAnalysis):
            _common_comparison(
                result, outputs, label_frames, labels, analysis, evaluation
            )
    return result


def _event_predict(
    result, merged, frames, grid, output, stage, label, analysis, evaluation
):
    """分别统计触发、完整成熟标签和无条件基线，不把重叠事件视为账户收益。"""
    from qrs.factor.evaluation.events import declared_event_paths

    cohort, paths = declared_event_paths(
        merged, frames, label, sorted(grid.date.unique())
    )
    cohort["segment"] = _segments(cohort, evaluation)
    baseline = merged.copy()
    baseline["segment"] = _segments(baseline, evaluation)
    observable = baseline.value.notna() & (
        pd.to_datetime(baseline.decision_at, utc=True)
        < pd.to_datetime(baseline.label_entry_at, utc=True)
    )
    # 同期每个可观察格都可入基准，按日期保存总和与分母，支持任意区间重聚合。
    calendar = sorted(grid.date.unique())
    paths_by_asset = {}
    offsets = range(label.horizon + 1)
    for symbol, prices in frames.items():
        asset = (
            str(prices.instrument_id.iloc[0]) if "instrument_id" in prices else symbol
        )
        prices = prices.set_index(_bar_keys(prices.date)).reindex(calendar)
        start = prices[label.entry_price.removeprefix("next_")].shift(-label.entry_lag)
        prices_at = pd.concat(
            [prices[label.exit_price].shift(-label.entry_lag - i) for i in offsets],
            axis=1,
        )
        known = pd.concat(
            [
                pd.to_datetime(prices.available_at, utc=True).shift(
                    -label.entry_lag - i
                )
                for i in offsets
            ],
            axis=1,
        )
        path = prices_at.div(start, axis=0) - 1
        path.columns = list(offsets)
        path["latest"] = known.max(axis=1).where(known.notna().all(axis=1))
        paths_by_asset[asset] = path
    full = pd.concat(paths_by_asset, names=["instrument_id", "date"]).reset_index()
    full = (
        baseline.loc[observable, ["instrument_id", "date", "decision_at"]]
        .merge(full, on=["instrument_id", "date"])
        .dropna()
    )
    full["label_mature_at"] = full["latest"]
    full["segment"] = _segments(full, evaluation)
    for (segment, day), rows in full.loc[full.segment.ne("excluded_boundary")].groupby(
        ["segment", "date"]
    ):
        result.event_benchmarks.append(
            dict(
                output_key=output,
                stage=stage,
                label_key=label.label_key,
                segment=segment,
                date=day,
                count=len(rows),
                sums=rows[list(offsets)].sum().tolist(),
            )
        )
    result.exclusions.append(
        {
            "output_key": output,
            "stage": stage,
            "label_key": label.label_key,
            "boundary_excluded_events": int(
                cohort.segment.eq("excluded_boundary").sum()
            ),
            "unavailable_event_labels": int(cohort.path_status.ne("defined").sum()),
        }
    )
    for segment in baseline.loc[
        baseline.segment.ne("excluded_boundary"), "segment"
    ].unique():
        events = cohort.loc[cohort.segment.eq(segment)]
        valid = events.loc[
            events.path_status.eq("defined") & events.label_value.notna()
        ]
        population = full.loc[full.segment.eq(segment)]
        total, count = len(events), len(valid)
        if count < analysis.min_events:
            result.failures.append(
                f"{output}/{stage}/{label.label_key}/{segment}成熟事件{count}少于{analysis.min_events}"
            )
        mean = float(valid.label_value.mean()) if count else None
        baseline_mean = (
            float(population[label.horizon].mean()) if len(population) else None
        )
        values = {
            "trigger_count": (float(total), "count"),
            "event_count": (float(count), "count"),
            "mean_forward_return": (mean, "decimal_return"),
            "median_forward_return": (
                float(valid.label_value.median()) if count else None,
                "decimal_return",
            ),
            "positive_return_fraction": (
                float(valid.label_value.gt(0).mean()) if count else None,
                "ratio",
            ),
            "baseline_mean_return": (baseline_mean, "decimal_return"),
            "mean_excess_return": (
                mean - baseline_mean
                if mean is not None and baseline_mean is not None
                else None,
                "decimal_return",
            ),
        }
        for metric, (value, unit) in values.items():
            _metric(
                result,
                output_key=output,
                stage=stage,
                label_key=label.label_key,
                segment=segment,
                method="event_path",
                metric=metric,
                value=value,
                unit=unit,
                status="defined" if value is not None else "undefined",
                reason=None if value is not None else "no_mature_events",
                sample_count=count,
                sample_total=total,
                sample_unit="events",
            )
        if not paths.empty and count:
            selected = paths.loc[paths.event_id.isin(valid.event_id)].copy()
            selected["output_key"] = output
            selected["stage"] = stage
            selected["label_key"] = label.label_key
            selected["segment"] = segment
            selected["method"] = "event_path"
            selected["horizon"] = label.horizon
            selected["trigger_count"] = total
            selected["observable_count"] = int(
                (baseline.segment.eq(segment) & observable).sum()
            )
            selected["overlap_policy"] = analysis.overlap_policy
            selected = selected.merge(
                valid[["event_id", "date", "decision_at"]],
                on="event_id",
                validate="many_to_one",
            )
            result.events.extend(selected.to_dict(orient="records"))


def _relations(
    result: DeclaredEvaluationResult,
    outputs: dict[tuple[str, str], pd.DataFrame],
    analysis: FeatureRelationsAnalysis,
) -> None:
    """按声明阶段生成两两逐期相关，样本不足及常数仍保存记录。"""
    for stage in analysis.stages:
        keys = analysis.output_keys
        # 逐期在各组件的共同资产上算相关，不构造跨期笛卡尔积。
        base = outputs[(keys[0], stage)]
        values = pd.DataFrame({key: outputs[(key, stage)]["value"] for key in keys})
        for (segment, day), index in base.groupby(
            ["segment", "date"], sort=True
        ).groups.items():
            sample = values.loc[index]
            mask = sample.notna().to_numpy(dtype=int)
            counts = mask.T @ mask
            pearson = sample.corr(min_periods=analysis.min_assets).to_numpy()
            ranks = sample.corr(
                method="spearman", min_periods=analysis.min_assets
            ).to_numpy()
            decision = base.loc[index, "decision_at"].max()
            for i, j in combinations_with_replacement(range(len(keys)), 2):
                reason = (
                    "sample_insufficient"
                    if counts[i, j] < analysis.min_assets
                    else "constant_component"
                    if not (np.isfinite(pearson[i, j]) and np.isfinite(ranks[i, j]))
                    else None
                )
                result.relations.append(
                    dict(
                        decision_at=decision,
                        date=day,
                        stage=stage,
                        segment=segment,
                        left_output_key=keys[i],
                        right_output_key=keys[j],
                        overlap_count=int(counts[i, j]),
                        expected_asset_count=len(index),
                        pearson=None if reason else float(pearson[i, j]),
                        spearman=None if reason else float(ranks[i, j]),
                        status=reason or "defined",
                    )
                )


def _common_comparison(
    result: DeclaredEvaluationResult,
    outputs: dict[tuple[str, str], pd.DataFrame],
    label_frames: dict[str, pd.DataFrame],
    labels: dict[str, ReturnLabel],
    analysis: StaticComparisonAnalysis,
    evaluation: EvaluationConfig | None,
) -> None:
    """组件与组合分别保留自身样本，并在全体有效交集上重算相关。"""
    stages = {
        output: "combined" if (output, "combined") in outputs else "processed"
        for output in analysis.output_keys
    }
    valid_keys: set[tuple[str, str]] | None = None
    for output, stage in stages.items():
        frame = outputs[(output, stage)]
        keys = set(
            frame.loc[frame["value"].notna(), ["date", "instrument_id"]].itertuples(
                index=False, name=None
            )
        )
        valid_keys = keys if valid_keys is None else valid_keys & keys
    for output, stage in stages.items():
        for key in analysis.label_keys:
            own = outputs[(output, stage)].merge(
                label_frames[key],
                on=["date", "instrument_id"],
                validate="one_to_one",
            )
            own["segment"] = _segments(own, evaluation)
            own["value"] = own["value"].where(
                own.label_entry_at.isna()
                | (
                    pd.to_datetime(own["decision_at"], utc=True)
                    < pd.to_datetime(own["label_entry_at"], utc=True)
                )
            )
            declaration = CrossSectionalAnalysis(
                kind="cross_sectional",
                output_keys=[output],
                stages=[cast(Stage, stage)],
                label_keys=[key],
                min_assets=analysis.min_assets,
                min_valid_periods=analysis.min_valid_periods,
                quantiles=None,
            )
            _predict(
                result,
                own,
                output=output,
                stage=stage,
                label=labels[key],
                analysis=declaration,
                method="static_comparison_own",
            )
            common = own.copy()
            mask = pd.Series(
                [
                    pair in (valid_keys or set())
                    for pair in common[["date", "instrument_id"]].itertuples(
                        index=False, name=None
                    )
                ],
                index=common.index,
            )
            common["value"] = common["value"].where(mask)
            _predict(
                result,
                common,
                output=output,
                stage=stage,
                label=labels[key],
                analysis=declaration,
                method="static_comparison_common",
            )
