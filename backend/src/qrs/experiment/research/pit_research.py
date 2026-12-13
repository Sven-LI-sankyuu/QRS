"""衔接冻结时点面板与既有因子实验，构建纯计算输入并返回统一Run工件。

本模块负责数据装配与研究编排，公式、处理和检验各自保持纯函数；
行情采用复权价格，规模与成交额使用原始价格和真实股数单位。
"""

from __future__ import annotations

import pandas as pd

from qrs.data.research.frames import panel_frames
from qrs.factor.definition.registry import get_factor
from qrs.factor.engine.processing import build_pit_exposures
from qrs.factor.evaluation.ablation import benjamini_hochberg_fdr, incremental_ablation
from qrs.factor.evaluation.statistics import _forward_returns, evaluate_factor
from qrs.factor.library.classic.fundamentals import CLASSIC_FACTORS


def validate_pit_experiment(settings, experiment):
    """核对实验主行情身份与面板冻结输入，提前验证所有请求视图和精确成员。"""
    from qrs.experiment.research.factor_parameters import FactorEvaluationParameters

    parsed = FactorEvaluationParameters.model_validate(experiment.factor_research)
    from qrs.data.research.input import prepare_research_input

    panel = prepare_research_input(settings, experiment.data, parsed.pit_panel)
    from qrs.factor.definition.specifications import ResearchEvaluationConfig

    if (
        isinstance(parsed.evaluation, ResearchEvaluationConfig)
        and panel.frequency == "10m"
        and parsed.evaluation.screening_cost_bps_grid is None
    ):
        raise ValueError("10分钟3.0评价尚未验收，请显式使用2.0 bar评价")

    if (
        isinstance(parsed.evaluation, ResearchEvaluationConfig)
        and panel.contract.calendar == "24/7"
        and parsed.evaluation.periods_per_year is None
    ):
        raise ValueError("全天研究须显式冻结 periods_per_year")
    if panel.frequency != "1d" and (
        parsed.evaluation.interval_unit != "bar"
        or "periods_per_year" not in parsed.evaluation.model_fields_set
        or parsed.evaluation.periods_per_year is None
    ):
        raise ValueError("日内研究必须显式冻结bar单位与periods_per_year")
    frames = panel_frames(
        panel,
        require_asset_growth=any(
            item.factor_id == "classic_asset_growth" for item in parsed.factors
        ),
    )
    from qrs.factor.library.catalogs import formula, panels_from_frames

    required = set()
    for item in parsed.factors:
        definition = get_factor(item.factor_id).definition
        if definition.source_library:
            compiled = formula(item.factor_id)
            if item.values_ref is None:
                required.update(compiled.root.fields)
            expected = get_factor(item.factor_id).definition.input_frequency
            if item.parameters["input_frequency"] != "native":
                expected = item.parameters["input_frequency"]
            if expected != panel.frequency:
                raise ValueError(
                    f"来源公式{item.factor_id}要求原生频率{expected}，当前为{panel.frequency}；请显式冻结频率转换后的独立来源"
                )
            if (
                item.values_ref is None
                and item.parameters["execution_backend"] == "torch_cuda_f64"
            ):
                from qrs.factor.engine.numerical import ArrayBackend

                ArrayBackend("torch_cuda_f64")
        elif definition.input_frequency in {"1d", "1m", "10m"} and (
            definition.input_frequency != panel.frequency
        ):
            raise ValueError(
                f"因子{item.factor_id}要求输入频率{definition.input_frequency}，"
                f"当前为{panel.frequency}；日频窗口不能隐式改为日内bar"
            )
    if required:
        panels_from_frames(frames, required)
    for item in parsed.factors:
        if item.processing.neutralize_industry:
            _ = panel.industry
        if item.processing.neutralize_beta:
            _ = panel.benchmark
    _ = panel.delisting_returns
    return panel


def evaluate_pit_outputs(
    parsed,
    panel,
    frames,
    observations,
    processed_frames,
    definitions,
    execution,
    references,
    data_ref=None,
):
    """在同一批量内核计算所有候选。具名报告直接复用每期结果。"""
    from qrs.factor.definition.specifications import ResearchEvaluationConfig
    from qrs.factor.evaluation.statistics import screening_parameters

    spec = (
        parsed.evaluation
        if isinstance(parsed.evaluation, ResearchEvaluationConfig)
        else None
    )
    if spec:
        # panel_frames 将股票原始开高低收统一乘以 adjclose/raw_close。
        basis = "none" if panel.contract.price_adjustment == "none" else "total_return"
        if any(x.price_adjustment != basis for x in spec.labels):
            raise ValueError("筛选标签与主行情价格口径不一致")
        parsed = parsed.model_copy(update={"evaluation": screening_parameters(spec)})
    from .workflow import StrategyFactorArtifacts

    exposures = build_pit_exposures(panel)
    raw_frames = observations
    processed = {
        item.factor_key: value
        for item, value in zip(parsed.factors, processed_frames, strict=True)
    }
    outputs, periods, quantiles, screening, tests, undefined = {}, [], [], [], {}, set()
    labels = _forward_returns(frames, parsed.evaluation, panel.delisting_returns)
    for instance in parsed.factors:
        transformed = processed[instance.factor_key]
        evaluation = evaluate_factor(
            transformed,
            frames,
            parsed.evaluation,
            delisting_returns=panel.delisting_returns,
            labels=labels,
        )
        outputs[instance.factor_key] = evaluation.metrics
        periods.append(evaluation.periods.assign(stage="processed", segment="all"))
        quantiles.append(
            evaluation.quantile_returns.assign(stage="processed", segment="all")
        )
        for horizon in parsed.evaluation.horizons:
            metric = evaluation.metrics["horizons"][str(horizon)]
            identity = f"{instance.factor_key}:{horizon}"
            p = metric["rank_ic_nw_pvalue"]
            tests[identity] = p if p is not None else 1
            if p is None:
                undefined.add(identity)
            screening.append(
                {
                    "factor_key": instance.factor_key,
                    "horizon": horizon,
                    "pvalue": p,
                    "period_count": metric["period_count"],
                    "evaluable_count": metric["evaluable_count"],
                    "expected_grid_count": metric["expected_grid_count"],
                }
            )
    corrected = benjamini_hochberg_fdr(tests)
    for row in screening:
        identity = f"{row['factor_key']}:{row['horizon']}"
        row["qvalue"] = None if identity in undefined else corrected[identity]
    report = {
        "factors": outputs,
        "screening": screening,
        "audit": {
            "candidate_count": len(processed),
            "hypothesis_count": len(tests),
            "defined_test_count": len(tests) - len(undefined),
            "classic_registered_count": len(CLASSIC_FACTORS),
            "fdr_family": "all_candidates_and_horizons; undefined_reserved_at_p1",
            "fdr_assumption": "independent_or_positive_dependence",
            "size_source": exposures.attrs.get("size_source"),
            "lineage": panel.lineage(),
            "input_assumptions": panel.research_assumptions(),
            "factor_availability_bound": "row decision_at bounds all PIT inputs",
            "synthetic": panel.request.price_feed.startswith("demo."),
            "financial_period": "latest_reported_period; no_implicit_annualization",
            "delisting_event_count": len(panel.delisting_returns),
            "execution": execution,
        },
    }
    if parsed.ablation_baseline_keys:
        comparisons = {}
        for horizon in (
            parsed.evaluation.horizons if spec else parsed.evaluation.horizons[:1]
        ):
            forward = labels.pivot(
                index="date",
                columns="instrument_id",
                values=f"forward_return_{horizon}",
            )
            comparisons[horizon] = incremental_ablation(
                processed,
                parsed.ablation_baseline_keys,
                forward,
                horizon=horizon,
                cost_bps=parsed.ablation_cost_bps,
                quantiles=parsed.evaluation.quantiles,
                min_assets=parsed.evaluation.min_assets,
                periods_per_year=parsed.evaluation.periods_per_year,
            )
        report["ablation"] = comparisons[parsed.evaluation.horizons[0]]
        if spec:
            report["ablation_by_label"] = {
                x.label_key: comparisons[x.horizon] for x in spec.labels
            }
    if spec:
        from .workflow import evaluate_strategy_outputs

        artifact = evaluate_strategy_outputs(
            pd.concat([*raw_frames, *processed.values()], ignore_index=True),
            frames,
            spec,
            data_ref=data_ref,
            observations=observations,
            definitions=definitions,
            references=references,
            screened=(
                pd.concat(periods, ignore_index=True),
                pd.concat(quantiles, ignore_index=True),
            ),
        )
        report["schema_version"] = "3.0"
        report["labels"] = {x.label_key: x.horizon for x in spec.labels}
        artifact.metrics["deep_research"] = report
        artifact.metadata.update(
            pit_panel=panel.request.model_dump(mode="json"),
            pit_lineage=panel.lineage(),
            research_assumptions=panel.research_assumptions(),
            execution=execution,
        )
        return artifact
    return StrategyFactorArtifacts(
        observations=pd.concat(raw_frames, ignore_index=True),
        values=pd.concat([*raw_frames, *processed.values()], ignore_index=True),
        metrics={
            "schema_version": "2.0",
            "research_method": "factor_evaluation",
            "outputs": outputs,
            "definitions": definitions,
            "evaluation": parsed.evaluation.model_dump(mode="json"),
            "deep_research": report,
        },
        periods=pd.concat(periods, ignore_index=True),
        quantiles=pd.concat(quantiles, ignore_index=True),
        relations=pd.DataFrame(),
        combinations=pd.DataFrame(),
        events=pd.DataFrame(),
        metadata={
            "factor_keys": list(processed),
            "output_keys": list(processed),
            "required_outputs": [],
            "pit_panel": panel.request.model_dump(mode="json"),
        },
        required_outputs=set(),
        value_references=references,
    )
