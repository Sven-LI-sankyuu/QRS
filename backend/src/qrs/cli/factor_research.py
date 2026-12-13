"""将时点因子筛选和消融挂载到既有factor命令，先冻结实验再执行。

演示只读取seed已发布的精确版本；通用配置可提供完整PITPanelRequest、
标准因子实例及显式方言表达式，JSON报告与正式Run工件来自同一计算。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from qrs.config import get_settings
from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import register_experiment
from qrs.experiment.research.factor_parameters import FactorEvaluationParameters
from qrs.experiment.runs.service import execute_experiment
from qrs.factor.definition.registry import get_factor
from qrs.factor.definition.specifications import ResearchEvaluationConfig
from qrs.factor.evaluation.statistics import (
    FactorEvaluationConfig,
    screening_parameters,
)
from qrs.factor.library.classic.fundamentals import CLASSIC_FACTORS
from qrs.io import read_json, read_yaml, write_yaml

CASE1_FACTORS = [
    "classic_mom_12_1",
    "classic_rev_5d",
    "classic_vol_20d",
    "classic_roe",
    "classic_bm_proxy",
]


def _parameters(
    settings,
    demo,
    config,
    factors,
    all_classic,
    neutralize_industry,
    neutralize_size,
    neutralize_beta,
    baselines,
    libraries=None,
    backend="numpy_f64",
    chunk_rows=256,
    neutralize_volatility=False,
):
    """冻结请求与处理默认值；显式配置内的全部参数均由严格模型校验。"""
    if demo == (config is not None):
        raise typer.BadParameter("--demo 与 --config 必须恰选一个")
    if demo:
        manifest = settings.storage_root / "demo/manifest.json"
        if not manifest.is_file():
            raise typer.BadParameter("演示数据不存在，请先在同一存储运行qrs demo seed")
        metadata = read_json(manifest)
        feeds = metadata["feeds"]
        request = PITPanelRequest(
            price_feed=f"demo.us_equity.1d.raw@{feeds['demo.us_equity.1d.raw']}",
            financial_feed=f"demo.us_financial_facts@{feeds['demo.us_financial_facts']}",
            industry_feed=f"demo.us_industry@{feeds['demo.us_industry']}",
            benchmark_feed=f"demo.us_benchmark.1d@{feeds['demo.us_benchmark.1d']}",
            universe=metadata["universe"],
            start=metadata["start"],
            end_exclusive=metadata["end_exclusive"],
        )
        if libraries == ["factorminer"]:
            if "demo.us_equity.10m.raw" not in feeds:
                raise typer.BadParameter(
                    "完整因子演示需要在独立空存储运行qrs demo seed --full-libraries"
                )
            request = request.model_copy(
                update={
                    "price_feed": "demo.us_equity.10m.raw@"
                    + feeds["demo.us_equity.10m.raw"],
                    "benchmark_feed": None,
                    "start": metadata["intraday_start"],
                    "end_exclusive": metadata["intraday_end_exclusive"],
                }
            )
        payload = {"pit_panel": request.model_dump(mode="json")}
    else:
        payload = read_yaml(config)
        if "pit_panel" not in payload:
            payload = {
                "pit_panel": PITPanelRequest.model_validate(payload).model_dump(
                    mode="json"
                )
            }
    if libraries and (factors or all_classic or "factors" in payload):
        raise typer.BadParameter("--library 与显式候选、--all-classic 只能选择一种")
    if libraries:
        from qrs.factor.library.catalogs import catalog

        selected = [
            entry["factor_id"]
            for name in libraries
            for entry in catalog(name)["entries"]
        ]
        if len(set(selected)) != len(selected):
            raise typer.BadParameter("来源目录选择重复")
        payload["factors"] = [
            {
                "factor_key": key,
                "factor_id": key,
                "parameters": {"execution_backend": backend, "chunk_rows": chunk_rows},
                "processing": {"normalization": "zscore"},
            }
            for key in selected
        ]
        payload.setdefault("evaluation", {})
        if libraries == ["factorminer"]:
            payload["evaluation"].update(interval_unit="bar", periods_per_year=252 * 39)
    elif backend != "numpy_f64" or chunk_rows != 256:
        raise typer.BadParameter(
            "命令行后端和时间块选项用于--library；显式候选请在配置内冻结"
        )
    if factors and all_classic:
        raise typer.BadParameter("--factor 与 --all-classic 不能同时指定")
    selected = list(CLASSIC_FACTORS) if all_classic else (factors or CASE1_FACTORS)
    if "factors" in payload and (factors or all_classic):
        raise typer.BadParameter("配置已有factors，请在配置中修改候选")
    if "factors" not in payload:
        payload["factors"] = [
            {
                "factor_key": key,
                "factor_id": key,
                "processing": {
                    "normalization": "zscore",
                    "direction_multiplier": -1
                    if get_factor(key).definition.direction.value == "negative"
                    else 1,
                },
            }
            for key in selected
        ]
    for instance in payload["factors"]:
        processing = instance.setdefault("processing", {})
        for name, enabled in [
            ("neutralize_industry", neutralize_industry),
            ("neutralize_size", neutralize_size),
            ("neutralize_beta", neutralize_beta),
            ("neutralize_volatility", neutralize_volatility),
        ]:
            if enabled:
                processing[name] = True
    raw = payload.get("evaluation", {})
    if raw.get("schema_version") == "3.0":
        spec = ResearchEvaluationConfig.model_validate(raw)
        screening_parameters(spec)
    else:
        if "schema_version" in raw:
            raise typer.BadParameter("快捷筛选要求具名 3.0 评价，旧实验按原合同复现")
        options = FactorEvaluationConfig.model_validate(
            {"undefined_policy": "report", **raw}
        )
        keys = [i["factor_key"] for i in payload["factors"]]
        panel = PITDataPanel(
            settings, PITPanelRequest.model_validate(payload["pit_panel"])
        )
        basis = "none" if panel.contract.price_adjustment == "none" else "total_return"
        labels = [
            dict(
                price_adjustment=basis,
                label_key=f"forward_{h}",
                horizon=h,
                entry_lag=options.entry_lag,
                entry_price=options.entry_price,
                exit_price=options.entry_price.removeprefix("next_"),
            )
            for h in options.horizons
        ]
        analyses = [
            dict(
                kind="cross_sectional",
                output_keys=keys,
                label_keys=[item["label_key"] for item in labels],
                min_assets=options.min_assets,
                quantiles=options.quantiles,
                min_valid_periods=options.min_valid_periods
                if options.undefined_policy == "reject"
                else 0,
            )
        ]
        if len(keys) > 1:
            analyses.append(
                dict(
                    kind="feature_relations",
                    output_keys=keys,
                    min_assets=options.min_assets,
                )
            )
        spec = ResearchEvaluationConfig.model_validate(
            dict(
                labels=labels,
                analyses=analyses,
                interval_unit=options.interval_unit,
                periods_per_year=options.periods_per_year,
                screening_cost_bps_grid=options.cost_bps_grid,
            )
        )
    payload["evaluation"] = spec.model_dump(mode="json")
    if baselines is not None:
        if baselines and "ablation_baseline_keys" in payload:
            raise typer.BadParameter(
                "配置已有ablation_baseline_keys，请在配置中修改基线"
            )
        payload.setdefault(
            "ablation_baseline_keys", baselines or [payload["factors"][0]["factor_key"]]
        )
    return FactorEvaluationParameters.model_validate(payload)


def _execute(parameters, settings, json_output):
    """复用正式Experiment注册、Run执行与工件发布，返回可直达的研究身份。"""
    panel = PITDataPanel(settings, parameters.pit_panel)
    feed_id, revision = parameters.pit_panel.price_feed.split("@")
    config = {
        "name": "PIT factor discovery and ablation",
        "mode": "research",
        "hypothesis": """检验冻结候选在历史成员截面上与未来收益的关系，
以及相对固定基线的增量；合成数据仅验证程序合同。""",
        "description": """使用精确行情、历史成员、已公开财报和行业版本，
按次日收盘入场及冻结持有期检验信息系数、稳健标准误、多重检验和费用敏感性。
消融使用同日可见信号和等权组合，不训练未来权重。
合成样本只验证时间和数值合同，结果不表示真实市场收益或独立样本证据。""",
        "data": {
            "feed_id": feed_id,
            "revision": revision,
            "frequency": panel.frequency,
            "price_adjustment": panel.contract.price_adjustment,
            "symbols": panel.symbols,
            "start": parameters.pit_panel.start,
            "end_exclusive": parameters.pit_panel.end_exclusive,
            "availability_policy": "reported_at",
            "survivorship_bias": "point_in_time",
            "universe_revision": parameters.pit_panel.universe,
        },
        "factor_research": parameters.model_dump(mode="json"),
    }
    registry = Registry(settings)
    with tempfile.TemporaryDirectory(prefix="qrs-factor-") as temporary:
        source = Path(temporary) / "research.yaml"
        write_yaml(source, config)
        experiment = register_experiment(settings, registry, source)
    records = execute_experiment(settings, registry, experiment.experiment_id)
    record = records[0]
    metrics = read_json(registry.get_run_path(record.run_id) / "factor_metrics.json")
    report = {
        "experiment_id": experiment.experiment_id,
        "run_id": record.run_id,
        "status": record.status.value,
        **metrics["deep_research"],
    }
    if json_output:
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        typer.echo(
            f"实验 {experiment.experiment_id}；运行 {record.run_id}；"
            f"候选 {report['audit']['candidate_count']}；"
            f"经典目录 {report['audit']['classic_registered_count']}"
        )
    return report


def register_commands(factor_app: typer.Typer) -> None:
    """沿用既有factor命名空间，增加筛选与增量消融两个命令。"""

    @factor_app.command("benchmark")
    def performance(
        profile: str = "small_interactive", backend: str = "numpy_f64", repeats: int = 3
    ):
        """对完整369项运行发行包内冻结的工程性能样本，不登记金融研究实验。"""
        from qrs.factor.engine.benchmark import benchmark

        typer.echo(
            json.dumps(
                benchmark(profile, backend, repeats=repeats),
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
        )

    @factor_app.command("screen")
    def screen(
        demo: bool = False,
        config: Path | None = None,
        factor: Annotated[list[str] | None, typer.Option("--factor")] = None,
        all_classic: bool = False,
        library: Annotated[list[str] | None, typer.Option("--library")] = None,
        backend: str = "numpy_f64",
        chunk_rows: int = 256,
        neutralize_industry: bool = False,
        neutralize_size: bool = False,
        neutralize_beta: bool = False,
        neutralize_volatility: bool = False,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ):
        """冻结并批量评价经典因子或配置中的表达式实例。"""
        settings = get_settings()
        parameters = _parameters(
            settings,
            demo,
            config,
            factor,
            all_classic,
            neutralize_industry,
            neutralize_size,
            neutralize_beta,
            None,
            library,
            backend,
            chunk_rows,
            neutralize_volatility,
        )
        _execute(parameters, settings, json_output)

    @factor_app.command("ablation")
    def ablation(
        demo: bool = False,
        config: Path | None = None,
        baseline: Annotated[list[str] | None, typer.Option("--baseline")] = None,
        factor: Annotated[list[str] | None, typer.Option("--factor")] = None,
        all_classic: bool = False,
        library: Annotated[list[str] | None, typer.Option("--library")] = None,
        backend: str = "numpy_f64",
        chunk_rows: int = 256,
        neutralize_industry: bool = False,
        neutralize_size: bool = False,
        neutralize_beta: bool = False,
        neutralize_volatility: bool = False,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ):
        """在冻结基线之上核验候选的正交预测力与组合增益。"""
        settings = get_settings()
        parameters = _parameters(
            settings,
            demo,
            config,
            factor,
            all_classic,
            neutralize_industry,
            neutralize_size,
            neutralize_beta,
            baseline or [],
            library,
            backend,
            chunk_rows,
            neutralize_volatility,
        )
        _execute(parameters, settings, json_output)
