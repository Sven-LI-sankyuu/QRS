"""衔接冻结时点面板与既有因子实验，构建纯计算输入并返回统一Run工件。

本模块负责数据装配与研究编排，公式、处理和检验各自保持纯函数；
行情采用复权价格，规模与成交额使用原始价格和真实股数单位。
"""

from __future__ import annotations

from datetime import time

import numpy as np
import pandas as pd

from qrs.data.research.pit_panel import PITDataPanel
from qrs.factor.definition.base import FactorContext
from qrs.factor.definition.registry import compute_factor, get_factor
from qrs.factor.engine.expression import SEMANTICS_VERSION, canonical_expression_hash
from qrs.factor.engine.processing import build_pit_exposures, process_factor_values
from qrs.factor.evaluation.ablation import benjamini_hochberg_fdr, incremental_ablation
from qrs.factor.evaluation.exposures import pit_raw_prices
from qrs.factor.evaluation.statistics import _forward_returns, evaluate_factor
from qrs.factor.library.classic.fundamentals import CLASSIC_FACTORS


def _assets_prior_year(panel: PITDataPanel) -> pd.Series:
    """选择同一财政期末的上年已知资产，披露与修订逐日受决策屏障约束。"""
    ref = panel.request.financial_feed
    if ref is None:
        raise ValueError("资产同比要求financial_feed")
    raw = panel._load(ref, observations=True)
    metric = "metric" if "metric" in raw else "concept"
    raw = raw.loc[raw[metric].eq("assets")].copy()
    records = []
    for day, decision in panel.decisions.items():
        known = raw.loc[raw.available_at.le(decision)]
        if "reported_at" in known:
            known = known.loc[pd.to_datetime(known.reported_at, utc=True).le(decision)]
        if "symbol" not in known:
            known = known.merge(
                panel._sec_issuers(ref, decision), on="cik", validate="many_to_many"
            )
        known = known.sort_values(
            ["symbol", "period_end", "available_at"]
        ).drop_duplicates(["symbol", "period_end"], keep="last")
        for symbol, facts in known.groupby("symbol"):
            latest = facts.iloc[-1]
            prior_end = (
                (pd.Timestamp(latest.period_end) - pd.DateOffset(years=1))
                .date()
                .isoformat()
            )
            previous = facts.loc[facts.period_end.astype(str).eq(prior_end)]
            records.append(
                {
                    "date": day,
                    "symbol": symbol,
                    "assets_prior_year": float(previous.value.iloc[-1])
                    if not previous.empty
                    else np.nan,
                }
            )
    if not records:
        return pd.Series(
            dtype=float,
            index=pd.MultiIndex.from_arrays([[], []], names=["date", "symbol"]),
        )
    return pd.DataFrame(records).set_index(["date", "symbol"]).assets_prior_year


def panel_frames(
    panel: PITDataPanel, *, require_asset_growth: bool = False
) -> dict[str, pd.DataFrame]:
    """构建完整交易网格，拆股复权与原始价量分开，缺日不前填。"""
    grid = pd.MultiIndex.from_product(
        [panel.decisions, panel.symbols], names=["date", "symbol"]
    )
    prices = pit_raw_prices(panel).reindex(grid)
    for required in [
        "adjclose",
        "raw_close",
        "raw_open",
        "raw_high",
        "raw_low",
        "volume",
    ]:
        if required not in prices:
            raise ValueError(f"PIT研究行情缺少明确口径字段: {required}")
    ratio = prices.adjclose / prices.raw_close
    result = pd.DataFrame(index=grid)
    for name in ("open", "high", "low", "close"):
        result[name] = prices[f"raw_{name}"] * ratio
    result["raw_close"], result["raw_volume"] = prices.raw_close, prices.volume
    result["volume"] = prices.volume
    result["source_volume"] = prices.volume / ratio
    if "amt" in prices:
        result["amt"] = prices.amt
    if "vwap" in prices:
        result["vwap"] = prices.vwap * ratio
    elif "amt" in prices:
        result["vwap"] = prices.amt / prices.volume.where(prices.volume > 0) * ratio
    if panel.request.financial_feed:
        fundamentals = panel.fundamentals()
        result = result.join(fundamentals)
        if "market_cap" not in result and "shares" in result:
            result["market_cap"] = prices.raw_close * result.shares
        if require_asset_growth:
            result["assets_prior_year"] = _assets_prior_year(panel).reindex(grid)
    if panel.request.benchmark_feed:
        benchmark = panel.benchmark
        if benchmark.index.get_level_values("symbol").nunique() != 1:
            raise ValueError("经典风险因子要求一个冻结基准")
        result["benchmark_close"] = result.index.get_level_values("date").map(
            benchmark.adjclose.droplevel("symbol")
        )
    if panel.request.industry_feed:
        industry = panel.industry.reindex(grid)
        for level in ("sector", "industry", "subindustry"):
            if level in industry:
                result[level] = industry[level]
    decisions = pd.Series(
        result.index.get_level_values("date").map(panel.decisions), index=grid
    )
    # 辅助事实按决策时刻对齐，以该时刻作为可见上界，避免回推到更早的行情发布时刻。
    result["available_at"] = decisions
    result["observed_at"] = result.available_at
    result["datetime"] = result.available_at
    return {
        symbol: result.xs(symbol, level="symbol")
        .reset_index()
        .assign(instrument_id=symbol)
        for symbol in panel.symbols
    }


def validate_pit_experiment(settings, experiment):
    """核对实验主行情身份与面板冻结输入，提前验证所有请求视图和精确成员。"""
    from qrs.experiment.research.factor_parameters import FactorEvaluationParameters

    parsed = FactorEvaluationParameters.model_validate(experiment.factor_research)
    panel = PITDataPanel(settings, parsed.pit_panel)
    if experiment.data.frequency != panel.frequency:
        raise ValueError("实验频率与冻结行情源不一致")
    if panel.frequency == "10m" and (
        parsed.evaluation.interval_unit != "bar"
        or "periods_per_year" not in parsed.evaluation.model_fields_set
    ):
        raise ValueError("日内研究必须显式冻结bar单位与periods_per_year")
    data = experiment.data
    if (
        f"{data.feed_id or data.dataset_id}@{data.revision}"
        != parsed.pit_panel.price_feed
        or str(data.start) != parsed.pit_panel.start
        or str(data.end_exclusive) != parsed.pit_panel.end_exclusive
        or set(data.symbols) != set(panel.symbols)
        or data.universe_revision != parsed.pit_panel.universe
    ):
        raise ValueError("实验主输入与冻结PIT面板身份、区间或成员冲突")
    if data.survivorship_bias != "point_in_time":
        raise ValueError("PIT研究必须声明point_in_time成员口径")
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


def run_pit_research(parsed, settings, *, data_ref=None):
    """按冻结实例计算、处理、筛选和消融，返回既有StrategyFactorArtifacts。"""
    from .workflow import StrategyFactorArtifacts

    panel = PITDataPanel(settings, parsed.pit_panel)
    frames = panel_frames(
        panel,
        require_asset_growth=any(
            item.factor_id == "classic_asset_growth" for item in parsed.factors
        ),
    )
    context = FactorContext(market_timezone="America/New_York", available_time=time(16))
    exposures = build_pit_exposures(panel)
    mask = panel.universe_mask
    raw_frames, processed, definitions, outputs = [], {}, {}, {}
    periods, quantiles, screening = [], [], []
    tests, undefined = {}, set()
    from qrs.factor.engine.execution import evaluate_batch
    from qrs.factor.library.catalogs import (
        formula,
        panels_from_frames,
        result_frame,
    )

    labels = _forward_returns(frames, parsed.evaluation, panel.delisting_returns)
    batches, source_raw, execution = {}, {}, []
    references = []
    for instance in parsed.factors:
        if (
            instance.values_ref is None
            and get_factor(instance.factor_id).definition.source_library
        ):
            batch_key = (
                instance.parameters["execution_backend"],
                instance.parameters["chunk_rows"],
            )
            batches.setdefault(batch_key, {})[instance.factor_key] = formula(
                instance.factor_id
            )
    for (backend, chunk_rows), formulas in batches.items():
        required = set().union(*(item.root.fields for item in formulas.values()))
        source_frames = {
            symbol: frame.assign(volume=frame.source_volume)
            for symbol, frame in frames.items()
        }
        panels = panels_from_frames(source_frames, required)
        batch = evaluate_batch(
            formulas,
            panels,
            membership=mask.reindex(index=next(iter(panels.values())).index),
            backend=backend,
            chunk_rows=chunk_rows,
        )
        execution.append(batch.diagnostics)
        for instance in parsed.factors:
            if instance.factor_key not in formulas:
                continue
            raw = result_frame(
                instance.factor_id,
                batch.values[instance.factor_key],
                frames,
                context,
                states=batch.states[instance.factor_key],
            )
            raw["factor_key"], raw["output_key"] = (
                instance.factor_key,
                instance.factor_key,
            )
            # 所有输入已通过同一PIT屏障，完整历史前缀给出保守的跨标的可见边界。
            clocks = (
                pd.concat(
                    [frame[["date", "available_at"]] for frame in frames.values()]
                )
                .groupby("date")
                .available_at.max()
                .sort_index()
                .cummax()
            )
            raw["available_at"] = pd.to_datetime(
                raw.date.astype(str).map(
                    {str(key): value for key, value in clocks.items()}
                ),
                utc=True,
            )
            raw["observed_at"] = raw.available_at
            source_raw[instance.factor_key] = raw
    for instance in parsed.factors:
        instance_frames = frames
        if instance.factor_id == "expression":
            instance_frames = {symbol: frame.copy() for symbol, frame in frames.items()}
            for symbol, frame in instance_frames.items():
                excluded = ~frame.date.map(mask[symbol])
                numeric = frame.select_dtypes(include="number").columns
                frame.loc[excluded, numeric] = np.nan
        if instance.values_ref is not None:
            from qrs.experiment.artifacts.factor_values import load_factor_values
            from qrs.io import detect_code_revision

            if data_ref is None:
                raise ValueError("PIT共享原始值需要完整冻结行情引用")
            source_raw[instance.factor_key] = load_factor_values(
                settings,
                instance.values_ref,
                instance.factor_id,
                instance.parameters,
                data_ref,
                detect_code_revision(
                    settings.backend_root, workspace=settings.workspace_root is not None
                ),
                instance.factor_key,
                pit_panel=parsed.pit_panel.model_dump(mode="json"),
            )
            execution.append(
                {
                    "factor_key": instance.factor_key,
                    "actual_backend": "frozen_values",
                    "reference": instance.values_ref.model_dump(mode="json"),
                }
            )
            references.append(
                {
                    "factor_key": instance.factor_key,
                    "reference": instance.values_ref.model_dump(mode="json"),
                }
            )
        raw = (
            source_raw[instance.factor_key]
            if instance.factor_key in source_raw
            else compute_factor(
                instance.factor_id,
                instance_frames,
                context,
                instance.parameters,
                factor_key=instance.factor_key,
            )
        )
        raw["decision_at"] = pd.to_datetime(
            raw.date.astype(str).map(
                {str(key): value for key, value in panel.decisions.items()}
            ),
            utc=True,
        )
        transformed = process_factor_values(
            raw,
            instance.processing,
            exposures=exposures,
            universe_mask=mask,
        )
        evaluation = evaluate_factor(
            transformed,
            frames,
            parsed.evaluation,
            delisting_returns=panel.delisting_returns,
            labels=labels,
        )
        raw_frames.append(raw)
        processed[instance.factor_key] = transformed
        outputs[instance.factor_key] = evaluation.metrics
        periods.append(evaluation.periods.assign(stage="processed", segment="all"))
        quantiles.append(
            evaluation.quantile_returns.assign(stage="processed", segment="all")
        )
        definition = get_factor(instance.factor_id).definition.model_dump(mode="json")
        definitions[instance.factor_key] = {
            "definition": definition,
            "parameters": instance.parameters,
            "processing": instance.processing.model_dump(mode="json"),
            "parameter_schema": get_factor(
                instance.factor_id
            ).parameter_model.model_json_schema(),
        }
        if instance.factor_id == "expression":
            definitions[instance.factor_key]["expression_lineage"] = {
                "factor_language": instance.parameters["factor_language"],
                "semantics_version": SEMANTICS_VERSION,
                "execution_backend": "panel_numpy_f64",
                "canonical_expression_hash": canonical_expression_hash(
                    instance.parameters["expression"],
                    instance.parameters["factor_language"],
                ),
            }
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
        horizon = parsed.evaluation.horizons[0]
        labels = _forward_returns(frames, parsed.evaluation, panel.delisting_returns)
        forward = labels.pivot(
            index="date", columns="instrument_id", values=f"forward_return_{horizon}"
        )
        report["ablation"] = incremental_ablation(
            processed,
            parsed.ablation_baseline_keys,
            forward,
            horizon=horizon,
            cost_bps=parsed.ablation_cost_bps,
            quantiles=parsed.evaluation.quantiles,
            min_assets=parsed.evaluation.min_assets,
            periods_per_year=parsed.evaluation.periods_per_year,
        )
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
