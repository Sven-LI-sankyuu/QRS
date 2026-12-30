"""用因子插件声明固定线性配方，展开共享依赖并保留每个输出自己的阶段。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pandas as pd

if TYPE_CHECKING:
    from qrs.experiment.research.factor_parameters import (
        FactorInstanceConfig,
        StaticCombinationConfig,
    )
    from qrs.factor.definition.base import FactorContext

from pydantic import BaseModel, ConfigDict, Field

from qrs.factor.definition.base import FactorDefinition, FactorRegistration
from qrs.factor.engine.processing import FactorProcessingConfig


class FixedParameters(BaseModel):
    """固定配方的参数由登记版本给出。"""

    model_config = ConfigDict(extra="forbid")


class LinearInput(FixedParameters):
    """叶子声明处理顺序，合成节点直接消费已有分数。"""

    factor_id: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    processing: FactorProcessingConfig = Field(default_factory=FactorProcessingConfig)
    weight: float = Field(allow_inf_nan=False)


def linear_factor(
    definition: FactorDefinition, inputs: dict[str, dict[str, Any]], warmup: int
) -> FactorRegistration:
    """工作区工厂声明带单位、时间与预热承诺的分数。"""
    parsed = {key: LinearInput.model_validate(x) for key, x in inputs.items()}
    if (
        len(inputs) < 2
        or abs(sum(abs(x.weight) for x in parsed.values()) - 1) > 1e-12
        or warmup < 0
        or definition.default_parameters
        or definition.primary_kind.value != "state"
        or definition.dependency_scope.value != "cross_asset"
        or definition.input_frequency != definition.output_frequency
    ):
        raise ValueError(f"{definition.factor_id} 线性分数的权重、类型、频率或预热无效")
    recipe = dict(
        inputs={key: x.model_dump(mode="json") for key, x in parsed.items()},
        warmup=warmup,
    )
    definition = definition.model_copy(
        update={
            "source_metadata": dict(definition.source_metadata, linear_recipe=recipe)
        }
    )

    def compute(
        frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
    ) -> pd.DataFrame:
        """独立样本和 CLI 校验调用同一套处理与合成函数。"""
        from qrs.factor.engine.combination import combine_factor_instances
        from qrs.factor.engine.research import compute_research_factors

        leaves, outputs = expand_linear(definition, definition.factor_id)
        _, processed, _, _ = compute_research_factors(
            list(leaves.values()), frames, context
        )
        values = {key: item for key, item in zip(leaves, processed, strict=True)}
        for key, combo in outputs.items():
            parts = [values[k] for k in combo.weights]
            start = max(p.loc[p.value.notna(), "decision_at"].min() for p in parts)
            result = combine_factor_instances(
                [p.loc[p.decision_at >= start] for p in parts],
                combo.weights,
                output_key=key,
            )
            values[key] = result.values.assign(factor_id=combo.factor_id)
        return values[definition.factor_id]

    def validate_dependencies() -> None:
        """在工作区登记前按因子规则检查引用。"""
        expand_linear(definition, definition.factor_id)

    return FactorRegistration(
        definition,
        FixedParameters,
        compute,
        lambda _: warmup,
        validate_dependencies=validate_dependencies,
    )


def expand_linear(
    root: FactorDefinition, key: str
) -> tuple[dict[str, FactorInstanceConfig], dict[str, StaticCombinationConfig]]:
    """按依赖顺序展开。相同键只可指向完全相同的实例，禁止重复方向处理。"""
    from qrs.experiment.research.factor_parameters import (
        FactorInstanceConfig,
        StaticCombinationConfig,
    )
    from qrs.factor.definition.registry import factor_warmup, get_factor

    leaves: dict[str, FactorInstanceConfig] = {}
    outputs: dict[str, StaticCombinationConfig] = {}

    def visit(definition: FactorDefinition, output: str, path: tuple[str, ...]) -> int:
        """检查依赖链并核实此节点的单位、时点与预热。"""
        name = definition.factor_id
        if name in path:
            raise ValueError("因子循环引用 " + " -> ".join((*path, name)))
        recipe = definition.source_metadata["linear_recipe"]
        if output in outputs:
            if outputs[output].factor_id != name:
                raise ValueError(f"合成输出重名 {output}")
            return int(recipe["warmup"])
        weights = {}
        periods = []
        for child, raw in recipe["inputs"].items():
            item = LinearInput.model_validate(raw)
            weights[child] = item.weight
            if item.factor_id in (*path, name):
                raise ValueError(
                    "因子循环引用 " + " -> ".join((*path, name, item.factor_id))
                )
            dep = get_factor(item.factor_id).definition
            if dep.output_frequency != definition.input_frequency:
                raise ValueError(f"{name}.{child} 输入时点频率不一致")
            if "linear_recipe" in dep.source_metadata:
                if item.parameters or item.processing != FactorProcessingConfig():
                    raise ValueError(f"{name}.{child} 禁止重复处理合成分数")
                periods.append(visit(dep, child, (*path, name)))
                unit = dep.output_unit
            else:
                instance = FactorInstanceConfig(
                    factor_key=child,
                    factor_id=item.factor_id,
                    parameters=item.parameters,
                    processing=item.processing,
                )
                if leaves.setdefault(child, instance) != instance:
                    raise ValueError(f"{name}.{child} 同名依赖的参数或处理不一致")
                periods.append(factor_warmup(item.factor_id, item.parameters))
                unit = {
                    "rank": "percentile",
                    "zscore": "zscore",
                    "robust_zscore": "zscore",
                }.get(item.processing.normalization.value, dep.output_unit)
            if unit != definition.output_unit:
                raise ValueError(f"{name}.{child} 单位不一致 {unit}")
        if max(periods) != recipe["warmup"] or min(periods) < 0:
            raise ValueError(f"{name} 声明预热与输入不一致 {periods}")
        if output in leaves or output in outputs:
            raise ValueError(f"合成输出重名 {output}")
        outputs[output] = StaticCombinationConfig(
            output_key=output, weights=weights, factor_id=name
        )
        return max(periods)

    visit(root, key, ())
    if leaves.keys() & outputs.keys():
        raise ValueError("合成输出与输入重名")
    return leaves, outputs
