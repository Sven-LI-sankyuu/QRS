"""把 Strategy 声明的 Factor 研究转换为统一、可校验的 Run 工件。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.contracts import DatasetRef
from qrs.data.assets.factor_frame import FactorStatus, validate_factor_frame
from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
)
from qrs.factor.definition.registry import compute_factor, get_factor
from qrs.factor.definition.specifications import ResearchEvaluationConfig
from qrs.factor.engine.processing import process_factor_values
from qrs.factor.evaluation.events import event_path_rows
from qrs.factor.evaluation.statistics import FactorEvaluationResult, evaluate_factor
from qrs.strategy.composition.factors import (
    combine_factor_instances,
    combine_factor_instances_rolling,
)


@dataclass(frozen=True)
class StrategyFactorArtifacts:
    """保存 Strategy 声明的全部因子研究事实。"""

    observations: pd.DataFrame
    values: pd.DataFrame
    metrics: dict[str, Any]
    periods: pd.DataFrame
    quantiles: pd.DataFrame
    relations: pd.DataFrame
    combinations: pd.DataFrame
    events: pd.DataFrame
    metadata: dict[str, Any]
    required_outputs: set[str]
    value_references: list[dict[str, Any]] = field(default_factory=list)

    @property
    def evaluation(self) -> FactorEvaluationResult:
        """为旧内部调用提供聚合评价视图。"""
        return FactorEvaluationResult(
            metrics=self.metrics,
            periods=self.periods,
            quantile_returns=self.quantiles,
        )


def _relationship_rows(values: pd.DataFrame, stage: str) -> list[dict[str, object]]:
    """逐决策时刻计算实例间 Pearson、Spearman 与重叠数。"""
    selected = values.loc[
        (values["stage"] == stage)
        & values["status"]
        .astype(str)
        .isin([FactorStatus.VALID.value, FactorStatus.CONFIRMED_NO_EVENT.value])
        & values["value"].notna()
    ]
    rows: list[dict[str, object]] = []
    for decision_at, group in selected.groupby("decision_at", sort=True):
        wide = group.pivot(index="instrument_id", columns="output_key", values="value")
        keys = sorted(str(item) for item in wide.columns)
        for left_index, left in enumerate(keys):
            for right in keys[left_index:]:
                if left == right:
                    series = wide[left].dropna()
                    overlap = series.to_frame()
                else:
                    overlap = wide[[left, right]].dropna()
                reason = None
                pearson: float | None = None
                spearman: float | None = None
                if len(overlap) < 2:
                    reason = "sample_insufficient"
                elif left == right and series.nunique() < 2:
                    reason = "constant_component"
                elif left != right and (
                    overlap[left].nunique() < 2 or overlap[right].nunique() < 2
                ):
                    reason = "constant_component"
                elif left == right:
                    pearson = 1.0
                    spearman = 1.0
                else:
                    pearson = float(overlap[left].corr(overlap[right]))
                    spearman = float(overlap[left].rank().corr(overlap[right].rank()))
                rows.append(
                    {
                        "decision_at": decision_at,
                        "stage": stage,
                        "left_output_key": left,
                        "right_output_key": right,
                        "overlap_count": len(overlap),
                        "pearson": pearson,
                        "spearman": spearman,
                        "status": reason or "defined",
                    }
                )
    return rows


def _evaluate_outputs(
    outputs: list[pd.DataFrame],
    frames: dict[str, pd.DataFrame],
    parameters: Any,
    sample_evaluation: Any | None = None,
) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    """逐输出评价并聚合为单一指标和明细工件。"""
    metrics: dict[str, Any] = {}
    periods: list[pd.DataFrame] = []
    quantiles: list[pd.DataFrame] = []
    for output in outputs:
        factor_id = str(output["factor_id"].iloc[0])
        if (
            factor_id != "combined"
            and get_factor(factor_id).definition.primary_kind.value == "event"
        ):
            visible = (
                output["observation_complete"].fillna(False).astype(bool)
                if "observation_complete" in output
                else output["status"]
                .astype(str)
                .isin(
                    [
                        FactorStatus.VALID.value,
                        FactorStatus.CONFIRMED_NO_EVENT.value,
                    ]
                )
            )
            if "event_triggered" in output:
                triggered = output["event_triggered"].fillna(False).astype(bool)
            elif "event_id" in output:
                triggered = output["event_id"].notna()
            else:
                raise ValueError(f"事件输出 {factor_id} 缺少原始事件身份")
            event_count = (
                int(output.loc[triggered, "event_id"].astype(str).nunique())
                if "event_id" in output
                else int(triggered.sum())
            )
            trigger_grid_count = int(triggered.sum())
            event_periods: list[dict[str, object]] = []
            for date_value, group in output.groupby("date", sort=True):
                group_visible = visible.loc[group.index]
                triggers = int(triggered.loc[group.index].sum())
                event_periods.append(
                    {
                        "date": date_value,
                        "output_key": str(output["output_key"].iloc[0]),
                        "horizon": 0,
                        "expected_asset_count": len(group),
                        "raw_valid_count": int(group_visible.sum()),
                        "label_valid_count": 0,
                        "evaluable_count": triggers,
                        "raw_coverage": float(group_visible.sum() / len(group)),
                        "label_coverage": 0.0,
                        "evaluable_coverage": float(triggers / len(group)),
                        "ic": None,
                        "rank_ic": None,
                        "correlation_status": "event_path_evaluation",
                        "label_mature_at": None,
                    }
                )
            output_key = str(output["output_key"].iloc[0])
            metrics[output_key] = {
                "schema_version": "2.0",
                "factor_id": factor_id,
                "output_key": output_key,
                "evaluation_method": "event_path",
                "event": {
                    "event_count": event_count,
                    "trigger_count": event_count,
                    "trigger_grid_count": trigger_grid_count,
                    "observable_count": int(visible.sum()),
                },
            }
            periods.append(pd.DataFrame(event_periods))
            continue
        result = evaluate_factor(output, frames, parameters.evaluation)
        output_key = str(output["output_key"].iloc[0])
        metrics[output_key] = result.metrics
        if sample_evaluation is not None:
            training_end = pd.Timestamp(
                sample_evaluation.training_end_exclusive, tz="UTC"
            )
            validation_end = pd.Timestamp(
                sample_evaluation.validation_end_exclusive, tz="UTC"
            )
            period_dates = pd.to_datetime(result.periods["date"], utc=True)
            maturity = pd.to_datetime(result.periods["label_mature_at"], utc=True)
            segment_masks = {
                "training": (period_dates < training_end) & (maturity < training_end),
                "validation": (period_dates >= training_end)
                & (period_dates < validation_end)
                & (maturity < validation_end),
                "final_observation": period_dates >= validation_end,
            }
            for horizon, horizon_metrics in result.metrics["horizons"].items():
                horizon_rows = result.periods.loc[
                    result.periods["horizon"].eq(int(horizon))
                ]
                horizon_metrics["segments"] = {}
                for name, mask in segment_masks.items():
                    selected = horizon_rows.loc[mask.loc[horizon_rows.index]]
                    defined = selected.loc[selected["correlation_status"].eq("defined")]
                    horizon_metrics["segments"][name] = {
                        "period_count": len(defined),
                        "evaluable_count": int(selected["evaluable_count"].sum()),
                        "mean_ic": (
                            float(defined["ic"].mean()) if not defined.empty else None
                        ),
                        "mean_rank_ic": (
                            float(defined["rank_ic"].mean())
                            if not defined.empty
                            else None
                        ),
                    }
        periods.append(result.periods)
        if not result.quantile_returns.empty:
            quantiles.append(result.quantile_returns)
    return (
        metrics,
        pd.concat(periods, ignore_index=True),
        pd.concat(quantiles, ignore_index=True) if quantiles else pd.DataFrame(),
    )


def _rolling_ic_history(
    inputs: list[pd.DataFrame],
    frames: dict[str, pd.DataFrame],
    evaluation: Any,
    *,
    horizon: int,
    correlation: str,
) -> pd.DataFrame:
    """构造逐期完整 IC 矩阵，并保留每期标签成熟时刻。"""
    history: pd.DataFrame | None = None
    value_column = "ic" if correlation == "pearson" else "rank_ic"
    for frame in inputs:
        key = str(frame["factor_key"].iloc[0])
        result = evaluate_factor(frame, frames, evaluation)
        selected = result.periods.loc[
            result.periods["horizon"].eq(horizon),
            ["date", "label_mature_at", value_column, "correlation_status"],
        ].copy()
        if selected.empty:
            raise ValueError(f"滚动组合组件 {key} 没有 horizon={horizon} 的评价")
        selected.loc[selected["correlation_status"] != "defined", value_column] = None
        selected = selected.rename(
            columns={value_column: key, "label_mature_at": f"{key}__mature_at"}
        ).drop(columns="correlation_status")
        history = (
            selected
            if history is None
            else history.merge(selected, on="date", how="outer", validate="one_to_one")
        )
    if history is None:
        raise ValueError("滚动组合没有组件评价历史")
    maturity_columns = [
        f"{str(frame['factor_key'].iloc[0])}__mature_at" for frame in inputs
    ]
    maturity = pd.DataFrame(
        {
            column: pd.to_datetime(history[column], utc=True, errors="raise")
            for column in maturity_columns
        }
    )
    reference_maturity = maturity[maturity_columns[0]]
    for column in maturity_columns[1:]:
        if not reference_maturity.equals(maturity[column]):
            raise ValueError("滚动组合组件的标签成熟时刻不一致")
    history["label_mature_at"] = reference_maturity
    return (
        history.drop(columns=maturity_columns)
        .sort_values("date")
        .reset_index(drop=True)
    )


def run_factor_research(
    parameters: Any,
    frames: dict[str, pd.DataFrame],
    sample_evaluation: Any | None = None,
    data_ref: DatasetRef | None = None,
    settings: Settings | None = None,
) -> StrategyFactorArtifacts:
    """计算实例、处理、组合、关系与评价工件，不启动交易引擎。"""
    from qrs.experiment.research.factor_parameters import (
        FactorEvaluationParameters,
        RollingCombinationConfig,
        StaticCombinationConfig,
    )

    parsed = FactorEvaluationParameters.model_validate(parameters)
    if parsed.pit_panel is not None:
        from .pit_research import run_pit_research

        if settings is None:
            raise ValueError("冻结PIT面板需要存储上下文")
        return run_pit_research(parsed, settings, data_ref=data_ref)
    context = FactorContext(market_timezone="America/New_York", available_time=time(16))
    observations: list[pd.DataFrame] = []
    processed: list[pd.DataFrame] = []
    definitions: dict[str, Any] = {}
    event_observations: list[pd.DataFrame] = []
    references: list[dict[str, Any]] = []
    for instance in parsed.factors:
        instance_frames = frames
        if instance.factor_id == "sec_asset_growth":
            from qrs.data.research.sec_read import align_asset_growth
            from qrs.factor.library.classic.sec_asset_growth import ParameterModel

            if settings is None:
                raise ValueError("SEC 辅助输入需要冻结存储上下文")
            financial = ParameterModel.model_validate(instance.parameters)
            instance_frames = align_asset_growth(
                settings, financial.sec_ref, frames, financial.max_age_days
            )
        if instance.values_ref is not None:
            from qrs.experiment.artifacts.factor_values import load_factor_values
            from qrs.io import detect_code_revision

            if settings is None or data_ref is None:
                raise ValueError("共享原始值读取需要完整冻结行情与存储上下文")
            raw = load_factor_values(
                settings,
                instance.values_ref,
                instance.factor_id,
                instance.parameters,
                data_ref,
                detect_code_revision(
                    settings.backend_root, workspace=settings.workspace_root is not None
                ),
                instance.factor_key,
            )
            references.append(
                {
                    "factor_key": instance.factor_key,
                    "reference": instance.values_ref.model_dump(mode="json"),
                }
            )
        elif isinstance(parsed.evaluation, ResearchEvaluationConfig):
            raw = _compute_alpha_factor(
                instance.factor_id,
                instance_frames,
                context,
                instance.parameters,
                factor_key=instance.factor_key,
                data_ref=data_ref,
            )
        else:
            raw = compute_factor(
                instance.factor_id,
                instance_frames,
                context,
                instance.parameters,
                factor_key=instance.factor_key,
            )
        transformed = process_factor_values(raw, instance.processing)
        observations.append(raw)
        if get_factor(instance.factor_id).definition.primary_kind.value == "event":
            event_observations.append(raw)
        processed.append(transformed)
        registration = get_factor(instance.factor_id)
        definitions[instance.factor_key] = {
            "definition": registration.definition.model_dump(mode="json"),
            "parameters": instance.parameters,
            "processing": instance.processing.model_dump(mode="json"),
            "parameter_schema": registration.parameter_model.model_json_schema(),
        }

    combinations_to_run = parsed.expanded_combinations()
    combination_values: list[pd.DataFrame] = []
    contribution_frames: list[pd.DataFrame] = []
    for combination in combinations_to_run:
        component_keys = (
            set(combination.weights)
            if isinstance(combination, StaticCombinationConfig)
            else set(combination.factor_keys)
        )
        inputs = [
            frame
            for frame in processed
            if str(frame["factor_key"].iloc[0]) in component_keys
        ]
        first_valid_times = [
            pd.to_datetime(
                frame.loc[
                    frame["status"].isin(
                        [
                            FactorStatus.VALID.value,
                            FactorStatus.CONFIRMED_NO_EVENT.value,
                        ]
                    ),
                    "decision_at",
                ],
                utc=True,
            ).min()
            for frame in inputs
        ]
        if any(pd.isna(item) for item in first_valid_times):
            raise ValueError(f"组合 {combination.output_key} 存在全期无效组件")
        common_start = max(first_valid_times)
        trimmed = [
            frame.loc[pd.to_datetime(frame["decision_at"], utc=True) >= common_start]
            for frame in inputs
        ]
        if isinstance(combination, StaticCombinationConfig):
            result = combine_factor_instances(
                trimmed,
                combination.weights,
                output_key=combination.output_key,
                max_age_seconds=combination.max_age_seconds,
                require_all=combination.require_all,
            )
        elif isinstance(combination, RollingCombinationConfig):
            history = _rolling_ic_history(
                trimmed,
                frames,
                parsed.evaluation,
                horizon=combination.horizon,
                correlation=combination.correlation,
            )
            result = combine_factor_instances_rolling(
                trimmed,
                history,
                output_key=combination.output_key,
                lookback=combination.lookback,
                min_periods=combination.min_periods,
                information_ratio=combination.method == "rolling_information_ratio",
                max_age_seconds=combination.max_age_seconds,
                require_all=combination.require_all,
            )
        else:
            raise TypeError(f"未知组合配置类型: {type(combination).__name__}")
        combination_values.append(result.values)
        contribution_frames.append(result.contributions)

    all_outputs = [*processed, *combination_values]
    all_values = pd.concat(
        [*observations, *processed, *combination_values], ignore_index=True
    )
    if isinstance(parsed.evaluation, ResearchEvaluationConfig):
        return evaluate_strategy_outputs(
            all_values,
            frames,
            parsed.evaluation,
            sample_evaluation,
            data_ref,
            observations=observations,
            contributions=contribution_frames,
            definitions=definitions,
            references=references,
        )
    metrics, periods, quantiles = _evaluate_outputs(
        all_outputs, frames, parsed, sample_evaluation
    )
    for combination, combined, contributions in zip(
        combinations_to_run,
        combination_values,
        contribution_frames,
        strict=True,
    ):
        component_common: dict[str, Any] = {}
        common_component_keys = (
            combination.weights
            if isinstance(combination, StaticCombinationConfig)
            else combination.factor_keys
        )
        for component_key in common_component_keys:
            component_frame = next(
                frame
                for frame in processed
                if str(frame["factor_key"].iloc[0]) == component_key
            )
            contribution = contributions.loc[
                contributions["component_key"].eq(component_key),
                [
                    "decision_at",
                    "instrument_id",
                    "component_value",
                    "component_status",
                ],
            ]
            common = combined.merge(
                contribution,
                on=["decision_at", "instrument_id"],
                how="inner",
                validate="one_to_one",
            )
            common["value"] = common.pop("component_value")
            common["factor_key"] = component_key
            common["output_key"] = f"{combination.output_key}__{component_key}__common"
            component_factor_id = str(component_frame["factor_id"].iloc[0])
            common["factor_id"] = component_factor_id
            if get_factor(component_factor_id).definition.primary_kind.value == "event":
                trigger_identity = component_frame[
                    ["decision_at", "instrument_id", "event_triggered"]
                ]
                common = common.merge(
                    trigger_identity,
                    on=["decision_at", "instrument_id"],
                    how="left",
                    validate="one_to_one",
                )
                observable = (
                    common["component_status"]
                    .astype(str)
                    .isin(
                        [
                            FactorStatus.VALID.value,
                            FactorStatus.CONFIRMED_NO_EVENT.value,
                        ]
                    )
                )
                component_common[component_key] = {
                    "evaluation_method": "event_path",
                    "trigger_grid_count": int(
                        common["event_triggered"].fillna(False).astype(bool).sum()
                    ),
                    "observable_count": int(observable.sum()),
                }
                continue
            evaluation = evaluate_factor(common, frames, parsed.evaluation)
            component_common[component_key] = evaluation.metrics["horizons"]
        metrics[combination.output_key]["component_common_sample"] = component_common
    all_values = pd.concat(
        [*observations, *processed, *combination_values], ignore_index=True
    )
    relation_rows: list[dict[str, object]] = []
    if parsed.outputs.relations:
        relation_rows.extend(_relationship_rows(all_values, "raw"))
        relation_rows.extend(_relationship_rows(all_values, "processed"))
    relations = pd.DataFrame(relation_rows)
    combinations = (
        pd.concat(contribution_frames, ignore_index=True)
        if contribution_frames
        else pd.DataFrame()
    )
    required_outputs = {
        name for name, enabled in parsed.outputs.model_dump().items() if bool(enabled)
    }
    if "relations" in required_outputs and relations.empty:
        raise ValueError("研究声明 relations，但没有生成关系样本")
    if "combinations" in required_outputs and combinations.empty:
        raise ValueError("研究声明 combinations，但没有生成组合样本")
    events = (
        pd.concat(
            [event_path_rows(frame, frames) for frame in event_observations],
            ignore_index=True,
        )
        if event_observations
        else pd.DataFrame()
    )
    if "events" in required_outputs and events.empty:
        raise ValueError("研究声明 events，但没有生成可评价的事件路径")
    return StrategyFactorArtifacts(
        observations=pd.concat(observations, ignore_index=True),
        values=all_values,
        metrics={
            "schema_version": "2.0",
            "research_method": "factor_evaluation",
            "outputs": metrics,
            "definitions": definitions,
            "evaluation": parsed.evaluation.model_dump(mode="json"),
        },
        periods=periods,
        quantiles=quantiles,
        relations=relations,
        combinations=combinations,
        events=events,
        metadata={
            "factor_keys": [item.factor_key for item in parsed.factors],
            "output_keys": [
                *[item.factor_key for item in parsed.factors],
                *[item.output_key for item in combinations_to_run],
            ],
            "clock": {
                "market_timezone": context.market_timezone,
                "decision_time": context.available_time.isoformat(),
            },
            "required_outputs": sorted(required_outputs),
        },
        required_outputs=required_outputs,
    )


def strategy_factor_artifacts(
    strategy_id: str,
    strategy_parameters: dict[str, Any],
    frames: dict[str, pd.DataFrame],
    sample_evaluation: Any | None = None,
    data_ref: DatasetRef | None = None,
    settings: Settings | None = None,
) -> StrategyFactorArtifacts | None:
    """调用 Strategy 声明的研究规格，未声明时返回空。"""
    from qrs.strategy.definition.registry import get_strategy

    _, strategy_class, _ = get_strategy(strategy_id)
    actual_provider = getattr(strategy_class, "research_artifacts", None)
    if actual_provider is not None:
        artifacts = actual_provider(
            strategy_parameters, frames, sample_evaluation, data_ref, settings
        )
        if not isinstance(artifacts, StrategyFactorArtifacts):
            raise TypeError("research_artifacts 必须交付真实 StrategyFactorArtifacts")
        return artifacts
    provider = getattr(strategy_class, "factor_research_parameters", None)
    if provider is None:
        return None
    specification = provider(strategy_parameters, len(frames))
    return run_factor_research(
        specification, frames, sample_evaluation, data_ref, settings
    )


class ResearchSampleError(ValueError):
    """声明的硬性样本要求失败，同时携带已计算的诊断工件。"""

    def __init__(self, message: str, artifacts: StrategyFactorArtifacts) -> None:
        """保存可供失败 Run 提交的实际输出。"""
        super().__init__(message)
        self.artifacts = artifacts


def evaluate_strategy_outputs(
    values: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    specification: ResearchEvaluationConfig,
    sample_evaluation: Any = None,
    data_ref: DatasetRef | None = None,
    *,
    observations: list[pd.DataFrame] | None = None,
    contributions: list[pd.DataFrame] | None = None,
    definitions: dict[str, Any] | None = None,
    references: list[dict[str, Any]] | None = None,
) -> StrategyFactorArtifacts:
    """评价策略实际标准输出，保留完整维度和诊断，不重复调用公式计算。

    自主策略可直接交付自己的组件或综合分数，通用因子策略复用同一入口。
    """
    from qrs.factor.evaluation.declared_evaluation import evaluate_declared

    validate_factor_frame(values)
    contributions = contributions or []
    evaluation = evaluate_declared(
        values, frames, specification, sample_evaluation, data_ref
    )
    required = {"combinations"} if contributions else set()
    if any(item.kind == "feature_relations" for item in specification.analyses):
        required.add("relations")
    artifact = StrategyFactorArtifacts(
        observations=pd.concat(observations, ignore_index=True)
        if observations
        else values.copy(),
        values=values,
        periods=pd.DataFrame(evaluation.periods),
        quantiles=pd.DataFrame(evaluation.quantiles),
        relations=pd.DataFrame(evaluation.relations),
        combinations=pd.concat(contributions, ignore_index=True)
        if contributions
        else pd.DataFrame(),
        events=pd.DataFrame(),
        metrics={
            "schema_version": "3.0",
            "outputs": {},
            "results": evaluation.results,
            "definitions": definitions or {},
            "evaluation": specification.model_dump(mode="json"),
            "diagnostics": {"sample_failures": evaluation.failures},
            "quality": evaluation.quality,
            "quality_series": evaluation.quality_series,
            "exclusions": evaluation.exclusions,
            "data": data_ref.model_dump(mode="json") if data_ref is not None else None,
        },
        metadata={
            "factor_keys": list(values["factor_key"].unique()),
            "output_keys": list(values["output_key"].unique()),
            "clock": {
                "market_timezone": "America/New_York",
                "calendar": "XNYS",
                "decision_time": "逐交易日实际收盘，含提前收盘",
                "availability_policy": data_ref.availability_policy
                if data_ref
                else "reported_at",
            },
            "required_outputs": sorted(required),
        },
        required_outputs=required,
        value_references=references or [],
    )
    if evaluation.failures:
        raise ResearchSampleError("; ".join(evaluation.failures), artifact)
    return artifact


def _compute_alpha_factor(
    factor_id: str,
    frames: dict[str, pd.DataFrame],
    context: FactorContext,
    parameters: dict[str, Any],
    *,
    factor_key: str | None = None,
    data_ref: DatasetRef | None = None,
) -> pd.DataFrame:
    """在统一研究网格调用已验收公式；动量与波动率使用真实 Alpha 入口。"""
    import exchange_calendars as xcals

    from qrs.factor.evaluation.alphalens import alpha_series

    parts = []
    calendar = xcals.get_calendar("XNYS")
    registration = get_factor(factor_id)
    if registration.definition.update_rule == "recursive_history":
        aligned = {}
        for symbol, original in frames.items():
            if not {"datetime", "available_at"} <= set(original):
                raise ValueError("递归因子需要标准 Bar 时间及实际 available_at")
            frame = original.copy()
            frame["date"] = pd.to_datetime(frame["date"]).dt.date
            start = data_ref.start if data_ref else min(frame["date"])
            end = (
                pd.Timestamp(data_ref.end_exclusive) - pd.Timedelta(days=1)
                if data_ref
                else max(frame["date"])
            )
            sessions = calendar.sessions_in_range(start, end)
            dates = [item.date() for item in sessions]
            aligned[symbol] = frame.set_index("date").reindex(dates).reset_index()
        result = compute_factor(
            factor_id, aligned, context, parameters, factor_key=factor_key
        )
        decision_times = {
            value: calendar.session_close(pd.Timestamp(value))
            for value in result["date"].unique()
        }
        result["decision_at"] = pd.to_datetime(
            result["date"].map(decision_times), utc=True
        )
        warmup = registration.warmup(
            registration.parameter_model.model_validate(parameters)
        )
        observation_index = result.groupby("instrument_id").cumcount()
        missing = result["value"].isna() & (observation_index >= warmup)
        result.loc[missing, "status"] = "input_missing"
        late = result["available_at"] > result["decision_at"]
        result.loc[late, "status"] = "not_yet_available"
        result.loc[late, "value"] = None
        validate_factor_frame(result)
        return result
    for symbol, original in frames.items():
        frame = original.copy()
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        if not {"datetime", "available_at"} <= set(frame):
            raise ValueError("新 Alpha 输入必须含标准 Bar 时间及实际 available_at")
        start = data_ref.start if data_ref else min(frame["date"])
        end = (
            pd.Timestamp(data_ref.end_exclusive) - pd.Timedelta(days=1)
            if data_ref
            else max(frame["date"])
        )
        sessions = calendar.sessions_in_range(start, end)
        dates = [item.date() for item in sessions]
        closes = pd.Series([calendar.session_close(item) for item in sessions])
        frame = frame.set_index("date").reindex(dates).reset_index()
        identifier = instrument_id_for_frame(original, symbol)
        if factor_id in {"price_momentum", "rolling_volatility"}:
            prices = pd.to_numeric(frame["close"], errors="raise")
            if (prices.dropna() <= 0).any():
                raise ValueError("Alpha 输入含非正价格")
            values = alpha_series(prices, factor_id, parameters)
            part = build_factor_frame(
                factor_id,
                {identifier: pd.DataFrame({"date": dates, "value": values})},
                context,
                factor_key=factor_key,
            )
        else:
            registration = get_factor(factor_id)
            frame["instrument_id"] = identifier
            part = registration.compute(
                {symbol: frame},
                registration.parameter_model.model_validate(parameters),
                context,
            ).reset_index(drop=True)
            if factor_key is not None:
                part["factor_key"] = factor_key
                part["output_key"] = factor_key
        available = pd.to_datetime(frame["available_at"], utc=True)
        observed = pd.to_datetime(frame["datetime"], utc=True)
        if (available < observed).any():
            raise ValueError("Alpha 输入的 available_at 早于 observed_at")
        if factor_id == "price_momentum":
            offsets = [parameters["lookback"], parameters.get("skip_recent", 0)]
        else:
            registration = get_factor(factor_id)
            warmup = registration.warmup(
                registration.parameter_model.model_validate(parameters)
            )
            offsets = list(range(warmup + 1))
        part["observed_at"] = (
            pd.concat([observed.shift(offset) for offset in offsets], axis=1)
            .max(axis=1)
            .fillna(closes)
        )
        part["available_at"] = (
            pd.concat([available.shift(offset) for offset in offsets], axis=1)
            .max(axis=1)
            .fillna(closes)
        )
        part["decision_at"] = closes
        registration = get_factor(factor_id)
        window = registration.warmup(
            registration.parameter_model.model_validate(parameters)
        )
        missing = (
            part["value"].isna() & part["status"].eq("warmup") & (part.index >= window)
        )
        part.loc[missing, "status"] = "input_missing"
        late = part["available_at"] > part["decision_at"]
        part.loc[late, "status"] = "not_yet_available"
        part.loc[late, "value"] = None
        if "observation_complete" in part:
            complete = part["status"].isin(["valid", "confirmed_no_event"])
            part["observation_complete"] = complete
            part.loc[~complete, "event_id"] = None
            part.loc[~complete, "event_revision"] = pd.NA
        validate_factor_frame(part)
        parts.append(part)
    return pd.concat(parts, ignore_index=True)
