"""核对回测重算使用的行情、基准及策略引用，供删除结果前检查。"""

from __future__ import annotations

from qrs.config import Settings
from qrs.data.assets.contracts import CrossFrequencyDatasetRef, DatasetRef
from qrs.data.assets.store import (
    benchmark_reference,
    load_dataset_frames,
    validate_dataset_ref,
)
from qrs.data.research.mixed import validate_mixed_dataset_ref
from qrs.experiment.definition.contracts import ResolvedRunConfig
from qrs.strategy.definition.registry import get_strategy


def verify_backtest_inputs(settings: Settings, config: ResolvedRunConfig) -> None:
    """沿正式回测的读取路径核对外部依赖，不启动撮合或执行网络请求。"""
    from qrs.data.assets.paths import resolve_dataset
    from qrs.data.research.sec_read import load_metrics
    from qrs.experiment.artifacts.factor_values import (
        FactorValuesRef,
        validate_factor_values_reference,
    )
    from qrs.factor.library.classic.sec_asset_growth import ParameterModel

    if config.portfolio is None or config.cost is None or config.execution is None:
        raise ValueError("冻结回测缺少资金、成本或执行参数")
    _, strategy, parameters = get_strategy(config.strategy_id)
    config.execution.require_strategy_units(strategy)
    parameters.model_validate(config.strategy_parameters)
    data = config.data
    if isinstance(data, CrossFrequencyDatasetRef):
        validate_mixed_dataset_ref(settings, data)
        return
    if not isinstance(data, DatasetRef):
        raise ValueError("外部导入结果没有本地回测配方")
    validate_dataset_ref(settings, data)
    if benchmark := benchmark_reference(data):
        load_dataset_frames(settings, benchmark)

    specification = config.research_specification
    if specification is None:
        provider = getattr(strategy, "factor_research_parameters", None)
        if callable(provider):
            built = provider(config.strategy_parameters, len(data.symbols))
            specification = (
                built.model_dump(mode="json") if hasattr(built, "model_dump") else built
            )
    financial = []
    from qrs.experiment.artifacts.factor_values import referenced_inputs

    panel = (specification or {}).get("pit_panel")
    if panel is not None and not isinstance(panel, dict):
        raise ValueError("冻结的时点数据配置须为对象")
    for item in referenced_inputs(
        specification or {},
        config.evaluation.model_dump(mode="json") if config.evaluation else None,
    ):
        if item["factor_id"] == "sec_asset_growth":
            financial.append(ParameterModel.model_validate(item["parameters"]).sec_ref)
        if item.get("values_ref") is not None:
            validate_factor_values_reference(
                settings,
                FactorValuesRef.model_validate(item["values_ref"]),
                item["factor_id"],
                item["parameters"],
                data,
                config.code_revision,
                processing=item.get("processing"),
                pit_panel=panel,
            )
    checked = set()
    for reference in financial:
        key = (reference.dataset_id, reference.revision, reference.availability_policy)
        if key in checked:
            continue
        path = resolve_dataset(
            settings, "sec", reference.dataset_id, reference.revision
        )
        _, manifest = load_metrics(path)
        query = manifest["request"]["query"]
        if (manifest["source_id"], manifest["dataset_id"], manifest["revision"]) != (
            "sec",
            *key[:2],
        ) or query["availability_policy"] != reference.availability_policy:
            raise ValueError(f"SEC 辅助输入身份或可用时间政策不匹配: {path}")
        checked.add(key)
