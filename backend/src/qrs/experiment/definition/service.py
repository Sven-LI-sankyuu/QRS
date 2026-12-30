"""实现实验创建输入到冻结合同的注册流程。

注册会校验策略参数和 Dataset 质量，解析代码身份，并原子写入不可复用的实验目录。
"""

from __future__ import annotations

import itertools
import json
import re
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from qrs.config import Settings
from qrs.contracts import RunMode
from qrs.data.assets.contracts import (
    CrossFrequencyDatasetRef,
    DatasetRef,
    ExternalDatasetRef,
    PlannedExternalDatasetRef,
)
from qrs.data.assets.store import validate_dataset_ref
from qrs.data.sources.registry import get_data_source
from qrs.experiment.definition.contracts import (
    BacktestSelectionConfig,
    ExperimentContract,
    ExperimentInput,
    PerformanceConfig,
    ResolvedRunConfig,
)
from qrs.experiment.definition.index import Registry
from qrs.io import detect_code_revision, read_yaml, write_yaml
from qrs.strategy.definition.registry import get_strategy, validate_parameters


def _slug(value: str) -> str:
    """从实验名称生成简短且安全的 ID 片段。"""
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:24] or "research"


def _experiment_id(name: str) -> str:
    """生成含日期、主题和随机后缀的永久实验 ID。"""
    date_part = datetime.now(UTC).strftime("%Y%m%d")
    return f"exp-{date_part}-{_slug(name)}-{secrets.token_hex(2)}"


def register_experiment(
    settings: Settings,
    registry: Registry,
    config_path: Path,
    *,
    group: str | None = None,
    tags: list[str] | None = None,
) -> ExperimentContract:
    """校验实验输入并保存冻结合同。"""
    config_path = config_path.expanduser().resolve()
    if not config_path.is_file():
        raise FileNotFoundError(f"实验配置不存在: {config_path}")
    experiment_input = ExperimentInput.model_validate(read_yaml(config_path))
    if experiment_input.parameter_space:
        raise ValueError(
            "新实验只允许一套固定参数；请使用 experiment register-batch 创建独立实验"
        )
    if group is not None:
        if not group.strip():
            raise ValueError("对照分组不能为空")
        experiment_input.group = group
    if tags:
        if any(not tag.strip() for tag in tags):
            raise ValueError("实验标签不能为空")
        experiment_input.tags = sorted(set(experiment_input.tags + tags))
    if (
        isinstance(experiment_input.data, DatasetRef)
        and experiment_input.data.source_id == "data_feed"
    ):
        from qrs.data.assets.feed_read import validate_new_research_availability

        data = experiment_input.data
        validate_new_research_availability(
            settings,
            f"{data.feed_id or data.dataset_id}@{data.revision}",
            data.symbols,
            str(data.start),
            str(data.end_exclusive),
        )
    definition = (
        get_strategy(experiment_input.strategy_id)[0]
        if experiment_input.strategy_id
        else None
    )
    if definition is not None:
        if experiment_input.mode not in definition.compatibility.modes:
            raise ValueError(
                f"{definition.strategy_id} 不支持 {experiment_input.mode.value}"
            )
        if experiment_input.mode is RunMode.BACKTEST:
            supported = definition.backtest_engines
            if experiment_input.engine is None and len(supported) == 1:
                experiment_input.engine = supported[0]
            if experiment_input.engine not in supported:
                raise ValueError(f"本实验必须选择已实现的回测引擎 {supported}")
            if experiment_input.engine not in {"vnpy", "mt5"}:
                from qrs.plugins import plugin_entries

                if experiment_input.engine not in plugin_entries(
                    "qrs.backtest_engines"
                ):
                    raise ValueError("选定的工作区回测引擎尚未登记")
            if experiment_input.engine == "mt5":
                raise ValueError(
                    "此引擎通过 register-plan 冻结计划，再导入已核验的标准包"
                )
    if (
        experiment_input.mode is RunMode.BACKTEST
        and experiment_input.execution is not None
    ):
        experiment_input.execution.require_strategy_units(
            get_strategy(experiment_input.strategy_id)[1]
            if experiment_input.strategy_id
            else None
        )
    pit_research = (
        experiment_input.mode is RunMode.RESEARCH
        and experiment_input.factor_research is not None
    )
    if pit_research:
        from qrs.data.assets.contracts import DataSourceDefinition
        from qrs.data.research.input import research_request
        from qrs.data.research.pit_panel import PITPanelRequest
        from qrs.experiment.research.pit_research import validate_pit_experiment

        raw_request = experiment_input.factor_research.get("pit_panel")
        request = research_request(
            experiment_input.data,
            PITPanelRequest.model_validate(raw_request) if raw_request else None,
        )
        experiment_input.factor_research["pit_panel"] = request.model_dump(mode="json")
        panel = validate_pit_experiment(settings, experiment_input)
        source = DataSourceDefinition(
            source_id="data_feed",
            name=panel.contract.feed_id,
            description="经过审计的冻结研究输入",
            markets=[panel.contract.topic],
            frequencies=[panel.frequency],
            data_kinds=[panel.contract.data_kind],
            supports_incremental_update=False,
        )
    elif isinstance(experiment_input.data, CrossFrequencyDatasetRef):
        from qrs.data.research.mixed import (
            get_mixed_data_source,
            validate_mixed_dataset_ref,
        )

        source = get_mixed_data_source(experiment_input.data.source_id).definition
        validate_mixed_dataset_ref(settings, experiment_input.data)
    else:
        if experiment_input.data.source_id == "data_feed":
            from qrs.data.research.feed_research import feed_source_definition

            source = feed_source_definition(settings, experiment_input.data)
        else:
            source = get_data_source(experiment_input.data.source_id).definition
        validate_dataset_ref(settings, experiment_input.data)
    if experiment_input.data.frequency not in source.frequencies:
        raise ValueError(
            f"data.frequency={experiment_input.data.frequency} 不在数据源 "
            f"{source.source_id} 的支持频率内"
        )
    if (
        definition
        and experiment_input.data.frequency not in definition.compatibility.frequencies
    ):
        raise ValueError(
            f"data.frequency={experiment_input.data.frequency} 不在策略 "
            f"{definition.strategy_id} 的兼容频率内"
        )
    if definition and not set(source.markets) & set(definition.compatibility.markets):
        raise ValueError(
            f"data.source_id={source.source_id} 的市场与策略 "
            f"{definition.strategy_id} 不兼容"
        )
    if (
        experiment_input.mode is RunMode.BACKTEST
        and experiment_input.engine == "vnpy"
        and isinstance(experiment_input.data, DatasetRef)
        and experiment_input.data.source_id == "data_feed"
    ):
        from qrs.data.research.feed_research import validate_feed_execution

        validate_feed_execution(settings, experiment_input.data)
    if experiment_input.auxiliary_fred is not None:
        from qrs.data.sources.us.fred.fred import consume_reference

        consume_reference(settings, experiment_input.auxiliary_fred)
        if experiment_input.auxiliary_fred.state_policy is not None:
            from qrs.data.research.fred_state import consume_states

            consume_states(settings, experiment_input.auxiliary_fred)
    if experiment_input.data.survivorship_bias == "point_in_time":
        point_in_time_mixed = (
            isinstance(experiment_input.data, CrossFrequencyDatasetRef)
            and experiment_input.data.quality_requirement == "research_ready"
        )
        if not point_in_time_mixed and not pit_research:
            raise ValueError(
                "逐时成员只能由 research_ready 跨频Dataset提供；"
                "其他输入请使用明确固定资产范围"
            )
    reserved = {"capital", "gross_exposure"}
    conflicts = reserved & set(experiment_input.strategy_parameters)
    conflicts |= reserved & set(experiment_input.parameter_space)
    if conflicts:
        raise ValueError(f"这些参数由 portfolio 统一控制: {sorted(conflicts)}")

    base_parameters = _base_strategy_parameters(experiment_input)

    def parse_variant(parameters):
        """按研究对象校验每个参数方案。"""
        if experiment_input.strategy_id is not None:
            return validate_parameters(experiment_input.strategy_id, parameters)
        from qrs.experiment.research.factor_parameters import FactorEvaluationParameters

        return FactorEvaluationParameters.model_validate(parameters).model_dump(
            mode="json"
        )

    base_parameters = parse_variant(base_parameters)
    variants = [
        parse_variant(parameters)
        for parameters in _expanded_parameter_values(
            base_parameters, experiment_input.parameter_space
        )
    ]
    keys = [json.dumps(item, sort_keys=True, allow_nan=False) for item in variants]
    if len(set(keys)) != len(keys):
        raise ValueError("参数空间包含重复的解析后方案")
    specifications = _research_specifications(experiment_input, variants)
    if (
        isinstance(experiment_input.data, DatasetRef)
        and experiment_input.data.source_id == "data_feed"
    ):
        from qrs.data.research.input import research_request
        from qrs.data.research.pit_panel import PITPanelRequest

        for specification in specifications:
            if specification.get("factors"):
                explicit = specification.get("pit_panel")
                request = research_request(
                    experiment_input.data,
                    PITPanelRequest.model_validate(explicit) if explicit else None,
                )
                specification["pit_panel"] = request.model_dump(mode="json")
    _validate_selection(experiment_input, specifications)
    if not pit_research and any(
        item["evaluation"].get("schema_version") == "3.0" for item in specifications
    ):
        from qrs.data.assets.paths import resolve_dataset
        from qrs.io import read_json

        data = experiment_input.data
        report = read_json(
            resolve_dataset(settings, data.source_id, data.dataset_id, data.revision)
            / "quality_report.json"
        )
        if (
            isinstance(data, DatasetRef)
            and data.availability_policy == "reported_at"
            and report.get("availability_verified") is not True
        ):
            raise ValueError(
                "新研究输入需要经审计的逐 Bar 实际 available_at，旧数据可使用旧评价合同"
            )

    contract_values = experiment_input.model_dump()
    contract_values["strategy_parameters" if definition else "factor_research"] = (
        base_parameters
    )
    contract_values["resolved_variants"] = variants
    contract_values["research_specifications"] = specifications
    if experiment_input.mode is RunMode.BACKTEST:
        requested_performance = experiment_input.performance or PerformanceConfig()
        contract_values["performance"] = PerformanceConfig(
            annual_risk_free_rate=requested_performance.annual_risk_free_rate,
            periods_per_year=(
                requested_performance.periods_per_year
                if requested_performance.periods_per_year is not None
                else _default_periods_per_year(experiment_input)
            ),
        ).model_dump()
    else:
        contract_values["performance"] = None
    code_revision = detect_code_revision(
        settings.backend_root, workspace=settings.workspace_root is not None
    )
    from qrs.experiment.artifacts.factor_values import (
        FactorValuesRef,
        validate_factor_values_reference,
    )

    for specification in specifications:
        from qrs.experiment.artifacts.factor_values import referenced_inputs

        for instance in referenced_inputs(
            specification,
            experiment_input.evaluation.model_dump(mode="json")
            if experiment_input.evaluation
            else None,
        ):
            if instance["factor_id"] == "sec_asset_growth":
                if isinstance(experiment_input.data, CrossFrequencyDatasetRef):
                    raise ValueError("跨频 Dataset 不支持 SEC 横截面辅助因子")
                from qrs.data.assets.paths import resolve_dataset
                from qrs.data.research.sec_read import load_metrics
                from qrs.factor.library.classic.sec_asset_growth import (
                    ParameterModel,
                )

                financial = ParameterModel.model_validate(instance["parameters"])
                _, financial_manifest = load_metrics(
                    resolve_dataset(
                        settings,
                        "sec",
                        financial.sec_ref.dataset_id,
                        financial.sec_ref.revision,
                    )
                )
                mapped = {
                    item["instrument_id"]
                    for item in financial_manifest["request"]["query"]["issuers"]
                }
                if (
                    not {
                        f"us_equity:{symbol}"
                        for symbol in experiment_input.data.symbols
                    }
                    <= mapped
                ):
                    raise ValueError("SEC 辅助输入缺少实验股票的发行人关系")
            if instance.get("values_ref") is not None:
                if isinstance(experiment_input.data, CrossFrequencyDatasetRef):
                    raise ValueError("跨频 Dataset 不支持共享 Factor Values 引用")
                validate_factor_values_reference(
                    settings,
                    FactorValuesRef.model_validate(instance["values_ref"]),
                    instance["factor_id"],
                    instance["parameters"],
                    experiment_input.data,
                    code_revision,
                    processing=instance.get("processing"),
                    pit_panel=specification.get("pit_panel"),
                    auxiliary_inputs=experiment_input.auxiliary_fred.model_dump(
                        mode="json"
                    )
                    if experiment_input.auxiliary_fred
                    else None,
                )
    snapshot = None if code_revision.startswith("git:") else "source_ref.json"
    contract = ExperimentContract(
        **contract_values,
        schema_version="3.0",
        experiment_id=_experiment_id(experiment_input.name),
        created_at=datetime.now(UTC),
        code_revision=code_revision,
        code_snapshot=snapshot,
        reproducibility="git_commit" if snapshot is None else "source_snapshot",
        source_config=str(config_path),
    )
    directory = settings.experiments_root / contract.experiment_id
    if directory.exists():
        raise FileExistsError(f"实验目录已存在，拒绝覆盖: {directory}")
    directory.mkdir(parents=False)
    try:
        write_yaml(directory / "experiment.yaml", contract.model_dump(mode="json"))
        from qrs.storage.source_snapshots import write_source_reference

        write_source_reference(
            settings, directory, code_revision, plan_path=config_path
        )
        (directory / "runs").mkdir()
        registry.register_experiment(contract, directory)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return contract


def _default_periods_per_year(experiment: ExperimentInput) -> int:
    """依据已支持的数据映射解析默认年化周期，未知市场要求显式填写。"""
    if experiment.data.frequency == "1d" and (
        experiment.data.instrument_mapping_revision == "us-equity-smart-v1"
    ):
        return 252
    raise ValueError("当前市场和频率无法推导 periods_per_year，请显式配置")


def _base_strategy_parameters(experiment: ExperimentInput) -> dict[str, Any]:
    """合并策略默认值、实验覆盖与账户级组合参数。"""
    if experiment.factor_research is not None:
        return dict(experiment.factor_research)
    definition, _, parameter_model = get_strategy(experiment.strategy_id)
    parameters = {**definition.default_parameters, **experiment.strategy_parameters}
    if experiment.mode is RunMode.BACKTEST:
        if experiment.portfolio is None:
            raise ValueError("backtest 缺少 portfolio")
        for field in ("capital", "gross_exposure"):
            if field in parameter_model.model_fields:
                parameters[field] = getattr(experiment.portfolio, field)
    return parameters


def _set_parameter_path(parameters: dict[str, Any], path: str, value: Any) -> None:
    """把一个经过语法检查的字段路径写入嵌套字典或列表。"""
    parts = path.split(".")
    if not path or any(not part for part in parts):
        raise ValueError(f"参数空间路径非法: {path}")
    current: Any = parameters
    for part in parts[:-1]:
        if isinstance(current, dict):
            if part not in current:
                raise ValueError(f"参数空间路径不存在: {path}")
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            position = int(part)
            if position >= len(current):
                raise ValueError(f"参数空间列表下标越界: {path}")
            current = current[position]
        else:
            raise ValueError(f"参数空间路径不能继续展开: {path}")
    leaf = parts[-1]
    if isinstance(current, dict):
        if leaf not in current:
            raise ValueError(f"参数空间字段不存在: {path}")
        current[leaf] = value
    elif isinstance(current, list) and leaf.isdigit():
        position = int(leaf)
        if position >= len(current):
            raise ValueError(f"参数空间列表下标越界: {path}")
        current[position] = value
    else:
        raise ValueError(f"参数空间路径不能写入: {path}")


def _expanded_parameter_values(
    base: dict[str, Any], parameter_space: dict[str, list[Any]]
) -> list[dict[str, Any]]:
    """展开嵌套参数路径，并拒绝父子路径同时被搜索。"""
    import copy

    names = sorted(parameter_space)
    for left, right in itertools.combinations(names, 2):
        if left.startswith(right + ".") or right.startswith(left + "."):
            raise ValueError(f"参数空间路径冲突: {left}, {right}")
    combinations = (
        itertools.product(*(parameter_space[name] for name in names)) if names else [()]
    )
    expanded: list[dict[str, Any]] = []
    for values in combinations:
        parameters = copy.deepcopy(base)
        for name, value in zip(names, values, strict=True):
            _set_parameter_path(parameters, name, value)
        expanded.append(parameters)
    return expanded


def load_contract(path: Path) -> ExperimentContract:
    """从实验目录或 YAML 文件读取冻结合同。"""
    contract_path = path / "experiment.yaml" if path.is_dir() else path
    raw = read_yaml(contract_path)
    if raw.get("schema_version") != "3.0":
        raise ValueError("实验合同需要显式离线转换为 3.0")
    return ExperimentContract.model_validate(raw)


def expand_run_configs(contract: ExperimentContract) -> list[ResolvedRunConfig]:
    """使用当前合同冻结的完整参数构建每个运行。"""
    resolved: list[ResolvedRunConfig] = []
    for index, parameters in enumerate(contract.resolved_variants):
        resolved.append(
            ResolvedRunConfig(
                schema_version=contract.schema_version,
                experiment_id=contract.experiment_id,
                strategy_id=contract.strategy_id,
                mode=contract.mode,
                engine=contract.engine,
                code_revision=contract.code_revision,
                data=contract.data,
                auxiliary_fred=contract.auxiliary_fred,
                strategy_parameters=parameters
                if contract.strategy_id is not None
                else {},
                portfolio=contract.portfolio,
                cost=contract.cost,
                execution=contract.execution,
                evaluation=contract.evaluation,
                performance=(
                    contract.performance
                    if contract.performance is not None
                    else PerformanceConfig(
                        annual_risk_free_rate=0.0, periods_per_year=240
                    )
                    if contract.mode is RunMode.BACKTEST
                    and not isinstance(
                        contract.data, (ExternalDatasetRef, PlannedExternalDatasetRef)
                    )
                    else None
                ),
                selection=contract.selection,
                research_specification=(
                    contract.research_specifications[index]
                    if contract.research_specifications
                    else None
                ),
            )
        )
    return resolved


def _validate_selection(
    experiment: ExperimentInput, specifications: list[dict[str, Any]]
) -> None:
    """核对具名验证选择已声明，且所有方案的评价含义一致。"""
    from qrs.factor.definition.specifications import (
        CrossSectionalAnalysis,
        ResearchEvaluationConfig,
    )

    selection = experiment.selection
    if selection is None:
        return
    if isinstance(selection, BacktestSelectionConfig):
        if experiment.mode is not RunMode.BACKTEST:
            raise ValueError("账户选择规则只用于 backtest")
        if experiment.evaluation is None:
            raise ValueError("回测自动选择必须声明 validation 样本分段")
        return
    if experiment.evaluation is None:
        raise ValueError("研究自动选择必须声明 validation 样本分段")
    if not specifications:
        raise ValueError("策略未声明公共 research_parameters 评价规格")
    signatures: list[str] = []
    for parameters in specifications:
        raw_evaluation = parameters["evaluation"]
        if raw_evaluation.get("schema_version") != "3.0":
            raise ValueError("具名选择要求 schema_version=3.0 的因子评价")
        evaluation = ResearchEvaluationConfig.model_validate(raw_evaluation)
        label = next(
            (
                item
                for item in evaluation.labels
                if item.label_key == selection.label_key
            ),
            None,
        )
        declaration = next(
            (
                item
                for item in evaluation.analyses
                if isinstance(item, CrossSectionalAnalysis)
                and selection.output_key in item.output_keys
                and selection.stage in item.stages
                and selection.label_key in item.label_keys
            ),
            None,
        )
        if label is None or declaration is None:
            raise ValueError("研究选择引用未声明的输出、阶段、标签或横截面分析")
        correlation = "pearson" if selection.metric == "mean_ic" else "spearman"
        if declaration.correlation not in {correlation, "both"}:
            raise ValueError("研究选择指标未由声明的相关方法生成")
        signatures.append(
            json.dumps(
                {
                    "label": label.model_dump(mode="json"),
                    "analysis": declaration.model_dump(mode="json"),
                },
                sort_keys=True,
            )
        )
    if len(set(signatures)) != 1:
        raise ValueError("参数搜索不能改变自动选择的标签定义、阶段或统计方法")


def _research_specifications(
    experiment: ExperimentInput, variants: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """在注册边界冻结能力规格，读取历史时无需再运行策略注册逻辑。"""
    from qrs.experiment.research.factor_parameters import FactorEvaluationParameters
    from qrs.factor.definition.specifications import StrategyResearchSpecification

    if experiment.factor_research is not None:
        return variants
    _, strategy_class, _ = get_strategy(experiment.strategy_id)
    provider = getattr(strategy_class, "research_parameters", None)
    backtest_provider = getattr(strategy_class, "factor_research_parameters", None)
    if provider is None and backtest_provider is None:
        if experiment.mode is RunMode.RESEARCH:
            raise ValueError(
                "纯统计策略必须声明公共 research_parameters 和实际输出能力"
            )
        return []
    if experiment.mode is RunMode.RESEARCH and not callable(
        getattr(strategy_class, "research_artifacts", None)
    ):
        raise ValueError("纯统计策略必须声明 research_artifacts 实际输出能力")
    result: list[dict[str, Any]] = []
    for parameters in variants:
        specification = (
            provider(parameters)
            if provider is not None
            else cast(Any, backtest_provider)(parameters, len(experiment.data.symbols))
        )
        if hasattr(specification, "model_dump"):
            specification = specification.model_dump(mode="json")
        parsed = (
            FactorEvaluationParameters.model_validate(specification)
            if "factors" in specification
            else StrategyResearchSpecification.model_validate(specification)
        )
        result.append(parsed.model_dump(mode="json"))
    return result
