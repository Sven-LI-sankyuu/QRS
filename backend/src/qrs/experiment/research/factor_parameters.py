"""定义不依赖交易引擎的通用因子实验的评价参数合同。"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.data.research.pit_panel import PITPanelRequest
from qrs.experiment.artifacts.factor_values import FactorValuesRef
from qrs.factor.definition.registry import get_factor, validate_factor_parameters
from qrs.factor.definition.specifications import (
    EventPathAnalysis,
    ResearchEvaluationConfig,
    StaticComparisonAnalysis,
)
from qrs.factor.engine.processing import FactorProcessingConfig
from qrs.factor.evaluation.statistics import FactorEvaluationConfig


class FactorInstanceConfig(BaseModel):
    """冻结一个实验内局部 Factor 实例的公式、参数和处理。"""

    model_config = ConfigDict(extra="forbid")

    factor_key: str = Field(
        pattern=r"^[a-z][a-z0-9_]{0,63}$",
        description="实验内因子实例的唯一标识，用于处理、组合及评价引用。",
    )
    factor_id: str = Field(
        description="平台正式注册的原生因子标识，决定计算公式与参数模型。"
    )
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description=("该因子实例的公式参数，按 factor_id 对应的专属模型严格校验。"),
    )
    processing: FactorProcessingConfig = Field(
        default_factory=FactorProcessingConfig,
        description="原始值的方向、去极值、标准化及有效期设置。",
    )
    values_ref: FactorValuesRef | None = Field(
        default=None,
        description=("可选的已注册因子数值版本引用；null 表示从输入数据现场计算。"),
    )

    @model_validator(mode="after")
    def validate_formula_parameters(self) -> FactorInstanceConfig:
        """在实验注册前使用公式专属模型校验完整参数。"""
        parsed = validate_factor_parameters(self.factor_id, self.parameters)
        self.parameters = parsed.model_dump(mode="json")
        return self


class StaticCombinationConfig(BaseModel):
    """冻结一个静态线性组合输出及其组件权重。"""

    model_config = ConfigDict(extra="forbid")

    output_key: str = Field(
        pattern=r"^[a-z][a-z0-9_]{0,63}$",
        description="实验内组合输出的唯一标识，不得与因子实例或其他输出重名。",
    )
    factor_id: str | None = Field(default=None, description="登记的固定配方身份。")
    values_ref: FactorValuesRef | None = Field(
        default=None, description="精确合成值引用。"
    )
    method: Literal["static_linear"] = Field(
        default="static_linear",
        description=("组合计算方法，固定为 static_linear，按声明权重线性合成。"),
    )
    weights: dict[str, float] = Field(
        min_length=2,
        description="静态组合的因子实例权重，绝对值之和必须为1，允许负权重。",
    )
    require_all: bool = Field(
        default=True, description="是否要求全部组件在当前决策时刻均有效，才输出组合值。"
    )
    max_age_seconds: int | None = Field(
        default=None,
        ge=0,
        description=(
            "数值允许沿用的最长秒数；null 表示不增加此项期限，仍遵守原数据的可用时间。"
        ),
    )
    ablation: Literal["none", "equal_weight", "leave_one_out", "all"] = Field(
        default="none",
        description=(
            "额外对照输出：none 不生成，equal_weight 生"
            "成等权对照，leave_one_out 逐一移除组件，all"
            " 同时生成。"
        ),
    )

    @model_validator(mode="after")
    def validate_weights(self) -> StaticCombinationConfig:
        """要求静态权重有限且绝对值之和为一。"""
        if any(not math.isfinite(float(value)) for value in self.weights.values()):
            raise ValueError("组合权重必须是有限数值")
        scale = sum(abs(value) for value in self.weights.values())
        if abs(scale - 1.0) > 1e-12:
            raise ValueError("组合权重绝对值之和必须等于 1")
        return self

    def expanded(self) -> list[StaticCombinationConfig]:
        """把显式消融声明展开为可独立评价的冻结输出。"""
        result = [self.model_copy(update={"ablation": "none"})]
        keys = sorted(self.weights)
        if self.ablation in {"equal_weight", "all"}:
            result.append(
                StaticCombinationConfig(
                    output_key=f"{self.output_key}_equal",
                    weights={key: 1.0 / len(keys) for key in keys},
                    require_all=self.require_all,
                    max_age_seconds=self.max_age_seconds,
                )
            )
        if self.ablation in {"leave_one_out", "all"}:
            if len(keys) < 3:
                raise ValueError("移除单个组件的消融至少需要三个组件")
            for removed in keys:
                retained = {
                    key: value for key, value in self.weights.items() if key != removed
                }
                scale = sum(abs(value) for value in retained.values())
                result.append(
                    StaticCombinationConfig(
                        output_key=f"{self.output_key}_without_{removed}",
                        weights={key: value / scale for key, value in retained.items()},
                        require_all=self.require_all,
                        max_age_seconds=self.max_age_seconds,
                    )
                )
        return result


class RollingCombinationConfig(BaseModel):
    """冻结仅使用已成熟历史标签拟合的滚动 IC 组合。"""

    model_config = ConfigDict(extra="forbid")

    output_key: str = Field(
        pattern=r"^[a-z][a-z0-9_]{0,63}$",
        description="实验内组合输出的唯一标识，不得与因子实例或其他输出重名。",
    )
    values_ref: FactorValuesRef | None = Field(
        default=None, description="精确合成值引用。"
    )
    method: Literal["rolling_ic", "rolling_information_ratio"] = Field(
        description=(
            "滚动权重方法：rolling_ic 使用历史信息系数（因子与"
            "未来收益相关性），rolling_information_r"
            "atio 使用其均值与波动之比，仅使用成熟标签。"
        )
    )
    factor_keys: list[str] = Field(
        min_length=2, description="滚动组合引用的因子实例标识列表，至少两个且不得重复。"
    )
    horizon: int = Field(
        gt=0,
        description=(
            "未来收益标签跨度，单位为交易日；标签必须成熟后才参与训练或评价。"
        ),
    )
    correlation: Literal["pearson", "spearman"] = Field(
        default="spearman",
        description=(
            "相关性方法：pearson 为线性相关，spearman 为秩相关，both 同时计算两者。"
        ),
    )
    lookback: int = Field(
        default=60,
        ge=2,
        description="滚动组合权重估算保留的历史统计期数，仅使用当时已成熟的标签。",
    )
    min_periods: int = Field(
        default=20,
        ge=2,
        description=("滚动组合拟合需要的最少有效历史统计期数，须不大于 lookback。"),
    )
    require_all: bool = Field(
        default=True, description="是否要求全部组件在当前决策时刻均有效，才输出组合值。"
    )
    max_age_seconds: int | None = Field(
        default=None,
        ge=0,
        description=(
            "数值允许沿用的最长秒数；null 表示不增加此项期限，仍遵守原数据的可用时间。"
        ),
    )
    ablation: Literal["none", "equal_weight", "leave_one_out", "all"] = Field(
        default="none",
        description=(
            "额外对照输出：none 不生成，equal_weight 生"
            "成等权对照，leave_one_out 逐一移除组件，all"
            " 同时生成。"
        ),
    )

    @model_validator(mode="after")
    def validate_window(self) -> RollingCombinationConfig:
        """拒绝重复组件及无法满足的滚动样本窗口。"""
        if len(self.factor_keys) != len(set(self.factor_keys)):
            raise ValueError("滚动组合 factor_keys 不能重复")
        if self.min_periods > self.lookback:
            raise ValueError("滚动组合 min_periods 不能大于 lookback")
        return self

    def expanded(self) -> list[StaticCombinationConfig | RollingCombinationConfig]:
        """展开滚动组合基准；移除组件的方案沿用相同规则重新拟合。"""
        result: list[StaticCombinationConfig | RollingCombinationConfig] = [
            self.model_copy(update={"ablation": "none"})
        ]
        keys = sorted(self.factor_keys)
        if self.ablation in {"equal_weight", "all"}:
            result.append(
                StaticCombinationConfig(
                    output_key=f"{self.output_key}_equal",
                    weights={key: 1.0 / len(keys) for key in keys},
                    require_all=self.require_all,
                    max_age_seconds=self.max_age_seconds,
                )
            )
        if self.ablation in {"leave_one_out", "all"}:
            if len(keys) < 3:
                raise ValueError("移除单个组件的滚动消融至少需要三个组件")
            for removed in keys:
                result.append(
                    self.model_copy(
                        update={
                            "output_key": f"{self.output_key}_without_{removed}",
                            "factor_keys": [key for key in keys if key != removed],
                            "ablation": "none",
                            "values_ref": None,
                        }
                    )
                )
        return result


class FactorResearchOutputs(BaseModel):
    """声明本次研究要求生成的可选分析工件。"""

    model_config = ConfigDict(extra="forbid")

    relations: bool = Field(
        default=False, description="是否额外输出因子之间的关系工件。"
    )
    combinations: bool = Field(
        default=False,
        description=("是否输出组合研究工件，须与是否配置 combinations 保持一致。"),
    )
    events: bool = Field(
        default=False, description="是否输出事件路径，3.0合同由显式event_path分析推导。"
    )


class FactorEvaluationParameters(BaseModel):
    """冻结通用 Factor 研究的实例、标签、评价和输出要求。"""

    model_config = ConfigDict(extra="forbid")
    pit_panel: PITPanelRequest | None = Field(
        default=None, description="可选冻结时点面板；启用深度统计与历史成员"
    )
    ablation_baseline_keys: list[str] = Field(
        default_factory=list, description="增量消融的基线因子实例列表，空列表关闭"
    )
    ablation_cost_bps: float = Field(
        default=10.0,
        ge=0,
        allow_inf_nan=False,
        description="消融费用敏感性诊断的单边基点费率",
    )

    factors: list[FactorInstanceConfig] = Field(
        min_length=1,
        description=("本次研究的因子实例列表，各实例必须有不同的 factor_key。"),
    )
    evaluation: FactorEvaluationConfig | ResearchEvaluationConfig = Field(
        default_factory=ResearchEvaluationConfig,
        description=(
            "显式冻结的标签与分析规格；新规格未声明收益分析时仅检查数值质量。"
        ),
    )
    combinations: list[StaticCombinationConfig | RollingCombinationConfig] = Field(
        default_factory=list,
        description="需要额外产生的静态或滚动组合输出，组件必须引用本次因子实例。",
    )
    outputs: FactorResearchOutputs = Field(
        default_factory=FactorResearchOutputs,
        description="选择额外研究工件；数值质量检查始终执行。",
    )
    output_keys: list[str] = Field(
        default_factory=list,
        description=(
            "实际输出的局部标识列表；可省略，由声明推导，显式填写时必须与实际输出一致。"
        ),
    )

    @model_validator(mode="after")
    def validate_identities(self) -> FactorEvaluationParameters:
        """拒绝实例、组合输出和组件引用冲突。"""
        self.expand_formulas()
        factor_keys = [item.factor_key for item in self.factors]
        if self.ablation_baseline_keys and self.pit_panel is None:
            raise ValueError("增量消融需要冻结pit_panel")
        if (
            self.pit_panel is not None
            and isinstance(self.evaluation, FactorEvaluationConfig)
            and self.combinations
        ):
            raise ValueError("2.0深度研究的组合须独立冻结；3.0支持共同处理后的组合")
        if len(set(self.ablation_baseline_keys)) != len(
            self.ablation_baseline_keys
        ) or set(self.ablation_baseline_keys) - set(factor_keys):
            raise ValueError("消融基线存在重复或未知实例")
        expanded = self.expanded_combinations()
        output_keys = [item.output_key for item in expanded]
        all_keys = [*factor_keys, *output_keys]
        if len(all_keys) != len(set(all_keys)):
            raise ValueError("factor_key 与 output_key 在同一 Run 内必须唯一")
        if self.output_keys and self.output_keys != all_keys:
            raise ValueError("output_keys 必须与声明的实际输出一致")
        self.output_keys = all_keys
        known = set(factor_keys)
        processed_only = {
            x.factor_key
            for x in self.factors
            if x.values_ref and x.values_ref.stage == "processed"
        }
        if processed_only and (
            self.ablation_baseline_keys
            or self.pit_panel
            and (
                isinstance(self.evaluation, FactorEvaluationConfig)
                or self.evaluation.screening_cost_bps_grid is not None
            )
        ):
            raise ValueError("深度筛选依赖原始输入，不能只传处理值")
        for combination in expanded:
            component_keys = (
                set(combination.weights)
                if isinstance(combination, StaticCombinationConfig)
                else set(combination.factor_keys)
            )
            unknown = sorted(component_keys - known)
            if unknown:
                raise ValueError(
                    f"组合 {combination.output_key} 引用了未知实例: {unknown}"
                )
            known.add(combination.output_key)
        if self.outputs.combinations != bool(self.combinations):
            raise ValueError("outputs.combinations 必须与 combinations 配置一致")
        if isinstance(self.evaluation, ResearchEvaluationConfig):
            for item in expanded:
                if isinstance(item, RollingCombinationConfig):
                    matches = [
                        label
                        for label in self.evaluation.labels
                        if label.horizon == item.horizon
                    ]
                    if len(matches) != 1:
                        raise ValueError("滚动配置的持有期必须精确对应唯一具名标签")
            if self.evaluation.screening_cost_bps_grid is not None:
                from qrs.factor.evaluation.statistics import screening_parameters

                screening_parameters(self.evaluation)
                cross = next(
                    a for a in self.evaluation.analyses if a.kind == "cross_sectional"
                )
                if (
                    self.pit_panel is None
                    or self.combinations
                    or cross.output_keys != factor_keys
                ):
                    raise ValueError(
                        "批量筛选要求冻结时点面板与完整候选顺序，组合独立声明"
                    )
            elif self.ablation_baseline_keys:
                raise ValueError("具名消融须声明筛选费率网格")
            has_events = any(
                isinstance(item, EventPathAnalysis) for item in self.evaluation.analyses
            )
            if self.outputs.events and not has_events:
                raise ValueError("事件输出需要显式声明event_path分析")
            self.outputs.events = has_events
            for analysis in self.evaluation.analyses:
                if isinstance(analysis, EventPathAnalysis):
                    instances = {item.factor_key: item for item in self.factors}
                    if any(
                        key not in instances
                        or get_factor(
                            instances[key].factor_id
                        ).definition.primary_kind.value
                        != "event"
                        for key in analysis.output_keys
                    ):
                        raise ValueError("事件分析只接收已登记的事件型因子输出")
                unknown_outputs = set(analysis.output_keys) - set(all_keys)
                if unknown_outputs:
                    raise ValueError(f"分析引用未知输出: {sorted(unknown_outputs)}")
                if isinstance(analysis, StaticComparisonAnalysis):
                    if not set(analysis.output_keys) & set(output_keys):
                        raise ValueError("静态对照必须包含一个组合输出")
                else:
                    for key in analysis.output_keys:
                        allowed = (
                            {"combined"} if key in output_keys else {"raw", "processed"}
                        )
                        if key in processed_only:
                            allowed = {"processed"}
                        if set(analysis.stages) - allowed:
                            raise ValueError(f"输出 {key} 的分析阶段不适用")
            relations = any(
                item.kind == "feature_relations" for item in self.evaluation.analyses
            )
            if self.outputs.relations and not relations:
                raise ValueError("新合同 outputs.relations 需要声明 feature_relations")
            self.outputs.relations = relations
        return self

    def expand_formulas(self) -> None:
        """把登记配方冻结为常规实例和组合列表，重读冻结规格时再次核对依赖。"""
        from qrs.factor.definition.linear import expand_linear

        if len({x.factor_key for x in self.factors}) != len(self.factors):
            raise ValueError("factor_key 在同一 Run 内必须唯一")
        leaves = {}
        bound: dict[str, StaticCombinationConfig] = {}
        registered = []
        for item in self.factors:
            definition = get_factor(item.factor_id).definition
            if "linear_recipe" in definition.source_metadata:
                if item.processing != FactorProcessingConfig():
                    raise ValueError(f"{item.factor_key} 禁止重复处理合成分数")
                registered.append((definition, item))
            else:
                if item.values_ref and item.values_ref.stage == "combined":
                    raise ValueError(f"{item.factor_key} 合成值不能作为原值")
                leaves[item.factor_key] = item
        for definition, item in registered:
            inputs, outputs = expand_linear(definition, item.factor_key)
            for k, v in inputs.items():
                if leaves.setdefault(k, v).model_copy(update={"values_ref": None}) != v:
                    raise ValueError(f"同名输入 {k} 参数或处理不一致")
            for k, output in outputs.items():
                if bound.setdefault(k, output).factor_id != output.factor_id:
                    raise ValueError(f"同名合成输出 {k}")
            if item.values_ref:
                bound[item.factor_key].values_ref = item.values_ref
        if registered and "outputs" not in self.model_fields_set:
            self.outputs.combinations = True
        self.factors = list(leaves.values())
        self.combinations = [*bound.values(), *self.combinations]
        if len({x.output_key for x in self.combinations}) != len(self.combinations):
            raise ValueError("组合 output_key 在同一 Run 内必须唯一")
        pending = {x.output_key: x for x in self.combinations}
        ordered = []

        def visit(key: str, path: tuple[str, ...]) -> None:
            """按输入排序并显示闭环路径。"""
            if key in path:
                raise ValueError("组合循环引用 " + " -> ".join((*path, key)))
            if key not in pending:
                return
            node = pending[key]
            if node.values_ref and node.values_ref.stage != "combined":
                raise ValueError(f"{key} 必须引用 combined")
            if isinstance(node, StaticCombinationConfig):
                if node.factor_id:
                    definition = get_factor(node.factor_id).definition
                    if "linear_recipe" not in definition.source_metadata:
                        raise ValueError(f"{key} 缺少登记配方")
                    inputs, outputs = expand_linear(definition, key)
                    for k, v in inputs.items():
                        if (
                            k not in leaves
                            or leaves[k].model_copy(update={"values_ref": None}) != v
                        ):
                            raise ValueError(f"{key} 输入 {k} 的参数或处理不一致")
                    for k, output in outputs.items():
                        actual = next(
                            (x for x in self.combinations if x.output_key == k), None
                        )
                        if (
                            not actual
                            or actual.model_copy(update={"values_ref": None}) != output
                        ):
                            raise ValueError(f"{key} 输入 {k} 的合成规则不一致")
                children = list(node.weights)
            else:
                children = node.factor_keys
            for child in children:
                visit(child, (*path, key))
            ordered.append(pending.pop(key))

        for key in list(pending):
            visit(key, ())
        self.combinations = ordered

    def expanded_combinations(
        self,
    ) -> list[StaticCombinationConfig | RollingCombinationConfig]:
        """返回包含等权和逐组件移除消融的实际执行配置。"""
        expanded: list[StaticCombinationConfig | RollingCombinationConfig] = []
        for combination in self.combinations:
            if isinstance(combination, StaticCombinationConfig):
                expanded.extend(combination.expanded())
            else:
                expanded.extend(combination.expanded())
        return expanded
