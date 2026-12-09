"""定义按标签和分析声明的因子评价规格。

新规格与旧固定收益评价分别解析；引用、阶段和统计方法在注册时明确校验，
数值质量检查始终存在，省略新评价配置表示只检查数值。
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator

from qrs.contracts import StrictModel

type Stage = Literal["raw", "processed", "combined"]


def _processed_stages() -> list[Stage]:
    """提供有明确字面类型的默认处理阶段。"""
    return ["processed"]


class ReturnLabel(StrictModel):
    """冻结未来收益的同类价格起止、交易期跨度及成熟规则。"""

    label_key: str = Field(
        pattern=r"^[a-z][a-z0-9_]{0,63}$",
        description="本次评价内的标签唯一标识，供分析与方案选择引用。",
    )
    target: Literal["forward_return"] = Field(
        default="forward_return",
        description=("未来收益标签的目标类型，当前固定为 forward_return。"),
    )
    entry_price: Literal["next_close", "next_open"] = Field(
        default="next_close", description="标签起点使用下一可交易期开盘价或收盘价。"
    )
    exit_price: Literal["close", "open"] = Field(
        default="close", description="标签终点价格类型，须与起点同为开盘或收盘。"
    )
    entry_lag: int = Field(
        default=1, ge=1, le=20, description="从决策日到标签起点的交易日间隔，至少为1。"
    )
    horizon: int = Field(
        ge=1,
        le=252,
        description=(
            "未来收益标签跨度，单位为交易日；标签必须成熟后才参与训练或评价。"
        ),
    )
    price_adjustment: Literal["total_return"] = Field(
        default="total_return",
        description="标签价格复权口径，当前使用包含分红的总回报复权。",
    )
    maturity_rule: Literal["latest_dependency_available_at"] = Field(
        default="latest_dependency_available_at",
        description="标签成熟时刻取所有依赖数据中最晚的真实可用时刻。",
    )
    unit: Literal["decimal_return"] = Field(
        default="decimal_return", description="输出数值的单位；收益标签使用小数收益率。"
    )

    @model_validator(mode="after")
    def validate_prices(self) -> ReturnLabel:
        """仅开放已实现的同类开盘或收盘价格起止。"""
        if self.entry_price.removeprefix("next_") != self.exit_price:
            raise ValueError("收益标签近期仅支持同类开盘或收盘价格起止")
        return self


class CrossSectionalAnalysis(StrictModel):
    """声明逐期横截面预测，相关与分组分别保留无定义状态。"""

    kind: Literal["cross_sectional"] = Field(
        description="此项分析的类型，决定逐期横截面、特征关系或静态组合对照计算。"
    )
    output_keys: list[str] = Field(
        min_length=1,
        description=(
            "实际输出的局部标识列表；可省略，由声明推导，显式填写时必须与实际输出一致。"
        ),
    )
    stages: list[Stage] = Field(
        default_factory=_processed_stages,
        description=(
            "参与统计或实际输出的阶段：raw 原始值、processed 处理值、combined 组合值。"
        ),
    )
    label_keys: list[str] = Field(
        min_length=1, description="本次分析引用的已声明标签标识列表。"
    )
    correlation: Literal["pearson", "spearman", "both"] = Field(
        default="both",
        description=(
            "相关性方法：pearson 为线性相关，spearman 为秩相关，both 同时计算两者。"
        ),
    )
    min_assets: int = Field(
        default=5,
        ge=2,
        description=(
            "每期统计需要的最少共同有效资产数，未满足时保存无定义状态与原因。"
        ),
    )
    min_valid_periods: int = Field(
        default=0,
        ge=0,
        description="聚合统计要求的最少有效期数；不足时保存无定义状态。",
    )
    quantiles: int | None = Field(
        default=5,
        ge=2,
        le=20,
        description="横截面分组数量；新规格允许 null 关闭分组分析。",
    )
    direction: Literal["positive", "negative"] = Field(
        default="positive",
        description=(
            "分组期望方向，positive 表示高分组优于低分组，negative 表示相反。"
        ),
    )
    ties: Literal["average_rank"] = Field(
        default="average_rank", description="并列值按平均秩处理，保持同值资产一致。"
    )
    group_weight: Literal["equal"] = Field(
        default="equal", description="分组内部资产权重规则，当前固定为等权。"
    )
    period_weight: Literal["equal"] = Field(
        default="equal", description="聚合不同评价期的权重规则，当前固定为等权。"
    )


class FeatureRelationsAnalysis(StrictModel):
    """声明同一期数值之间的两两关系及其重叠样本。"""

    kind: Literal["feature_relations"] = Field(
        description="此项分析的类型，决定逐期横截面、特征关系或静态组合对照计算。"
    )
    output_keys: list[str] = Field(
        min_length=2,
        description=(
            "实际输出的局部标识列表；可省略，由声明推导，显式填写时必须与实际输出一致。"
        ),
    )
    stages: list[Stage] = Field(
        default_factory=_processed_stages,
        description=(
            "参与统计或实际输出的阶段：raw 原始值、processed 处理值、combined 组合值。"
        ),
    )
    min_assets: int = Field(
        default=5,
        ge=2,
        description=(
            "每期统计需要的最少共同有效资产数，未满足时保存无定义状态与原因。"
        ),
    )
    period_weight: Literal["equal"] = Field(
        default="equal", description="聚合不同评价期的权重规则，当前固定为等权。"
    )


class StaticComparisonAnalysis(StrictModel):
    """声明同一 Run 静态分数与组件在共同样本上的预测对照。"""

    kind: Literal["static_comparison"] = Field(
        description="此项分析的类型，决定逐期横截面、特征关系或静态组合对照计算。"
    )
    output_keys: list[str] = Field(
        min_length=2,
        description=(
            "实际输出的局部标识列表；可省略，由声明推导，显式填写时必须与实际输出一致。"
        ),
    )
    label_keys: list[str] = Field(
        min_length=1, description="本次分析引用的已声明标签标识列表。"
    )
    min_assets: int = Field(
        default=5,
        ge=2,
        description=(
            "每期统计需要的最少共同有效资产数，未满足时保存无定义状态与原因。"
        ),
    )
    min_valid_periods: int = Field(
        default=0,
        ge=0,
        description="聚合统计要求的最少有效期数；不足时保存无定义状态。",
    )
    period_weight: Literal["equal"] = Field(
        default="equal", description="聚合不同评价期的权重规则，当前固定为等权。"
    )


type Analysis = Annotated[
    CrossSectionalAnalysis | FeatureRelationsAnalysis | StaticComparisonAnalysis,
    Field(discriminator="kind"),
]


class ResearchEvaluationConfig(StrictModel):
    """新版本只生成明确声明的分析和默认数值质量检查。"""

    schema_version: Literal["3.0"] = Field(
        default="3.0", description="此项配置的合同版本，决定标签与统计语义。"
    )
    labels: list[ReturnLabel] = Field(
        default_factory=list,
        description="明确声明的未来收益标签列表，label_key 必须唯一。",
    )
    analyses: list[Analysis] = Field(
        default_factory=list,
        description="需要执行的分析列表，仅生成明确声明的分析结果。",
    )

    @model_validator(mode="after")
    def validate_references(self) -> ResearchEvaluationConfig:
        """标签身份唯一，分析内部引用不得重复或悬空。"""
        keys = [label.label_key for label in self.labels]
        if len(set(keys)) != len(keys):
            raise ValueError("label_key 不能重复")
        identities: set[tuple[str, str, str, str | None]] = set()
        for analysis in self.analyses:
            if len(set(analysis.output_keys)) != len(analysis.output_keys):
                raise ValueError("分析 output_keys 不能重复")
            labels = getattr(analysis, "label_keys", [])
            if len(set(labels)) != len(labels) or set(labels) - set(keys):
                raise ValueError("分析引用了重复或未知标签")
            stages = getattr(analysis, "stages", ["processed"])
            if not stages or len(set(stages)) != len(stages):
                raise ValueError("分析 stages 必须非空且唯一")
            for output in analysis.output_keys:
                for stage in stages:
                    for label in labels or [None]:
                        identity = (analysis.kind, output, stage, label)
                        if identity in identities:
                            raise ValueError(f"分析重复声明同一统计维度: {identity}")
                        identities.add(identity)
        return self


class StrategyResearchOutput(StrictModel):
    """描述自主策略实际产生的分数，允许使用自身计算逻辑。"""

    output_key: str = Field(
        pattern=r"^[a-z][a-z0-9_]{0,63}$", description="本次研究输出的唯一标识。"
    )
    stages: list[Stage] = Field(min_length=1, description="策略实际产生的数值阶段。")
    unit: str = Field(min_length=1, pattern=r"\S", description="输出值的明确单位。")
    source: str = Field(
        min_length=1, pattern=r"\S", description="计算来源，说明使用的数据和生成规则。"
    )


class StrategyResearchSpecification(StrictModel):
    """自主策略的公共输出与评价规格，不要求重算通用因子配方。"""

    outputs: list[StrategyResearchOutput] = Field(
        min_length=1, description="策略实际产生的研究输出定义。"
    )
    evaluation: ResearchEvaluationConfig = Field(
        default_factory=ResearchEvaluationConfig, description="冻结的标签与分析规格。"
    )
    output_keys: list[str] = Field(
        default_factory=list, description="实际输出标识，可省略；显式填写须与输出一致。"
    )

    @model_validator(mode="after")
    def validate_outputs(self) -> StrategyResearchSpecification:
        """分析引用必须属于策略声明的真实输出和阶段。"""
        keys = [item.output_key for item in self.outputs]
        if len(set(keys)) != len(keys):
            raise ValueError("自主策略 output_key 必须唯一")
        if self.output_keys and self.output_keys != keys:
            raise ValueError("output_keys 与真实输出声明不一致")
        self.output_keys = keys
        stages = {item.output_key: item.stages for item in self.outputs}
        for analysis in self.evaluation.analyses:
            for key in analysis.output_keys:
                if key not in stages:
                    raise ValueError(f"分析引用未声明策略输出: {key}")
                for stage in getattr(analysis, "stages", []):
                    if stage not in stages[key]:
                        raise ValueError(f"策略输出 {key} 未声明阶段 {stage}")
        return self
