"""所属业务的只读响应合同，保存可查询的事实及缺失信息。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import ConfigDict, Field

from qrs.contracts import QueryModel
from qrs.experiment.query.models import ExperimentSummary


class FactorResearchReference(QueryModel):
    """描述一项冻结实验对当前公式的局部实例引用。"""

    experiment_id: str
    experiment_name: str
    hypothesis: str
    mode: str
    status: str
    created_at: str
    factor_keys: list[str]
    parameters: list[dict[str, Any]]
    completed_run_count: int
    failed_run_count: int
    latest_run_at: str | None = None


class FactorSummary(QueryModel):
    """描述因子库列表所需的定义和实际研究进度。"""

    schema_version: str
    factor_id: str
    name: str
    description: str
    direction: str
    primary_kind: str
    tags: dict[str, list[str]]
    input_frequency: str
    output_frequency: str
    dependency_scope: str
    value_domain: str
    data_requirements: list[str]
    output_unit: str
    default_parameters: dict[str, int | float | str | bool]
    source_library: str | None = None
    source_metadata: dict[str, Any] = Field(default_factory=dict)
    research_count: int = 0
    completed_run_count: int = 0
    failed_run_count: int = 0
    latest_research_at: str | None = None


class FactorDetail(FactorSummary):
    """返回当前定义、参数 Schema 和关联研究。"""

    definition_version: str | None = None

    formula: str
    update_rule: str
    field_units: dict[str, str]
    time_rule: str
    module_path: str
    parameter_schema: dict[str, Any]
    research: list[FactorResearchReference]
    experiments: list[ExperimentSummary] = Field(default_factory=list)


class FactorValueRow(QueryModel):
    """表示一个原始、处理或组合后的因子数值格。"""

    model_config = ConfigDict(extra="allow")

    schema_version: str
    date: str
    observed_at: str
    available_at: str
    decision_at: str
    instrument_id: str
    factor_id: str
    factor_key: str
    output_key: str
    stage: str
    value: float | None
    status: str


class FactorPeriodRow(QueryModel):
    """表示一个输出在单个决策期和窗口上的评价。"""

    date: str
    output_key: str
    horizon: int
    stage: str | None = None
    label_key: str | None = None
    segment: str | None = None
    method: str | None = None
    quantile_status: str | None = None
    expected_asset_count: int
    raw_valid_count: int
    label_valid_count: int
    evaluable_count: int
    raw_coverage: float
    label_coverage: float
    evaluable_coverage: float
    ic: float | None
    rank_ic: float | None
    correlation_status: str
    label_mature_at: str | None


class FactorQuantileRow(QueryModel):
    """表示一个决策期内单组标签收益及样本数。"""

    date: str
    output_key: str
    horizon: int
    stage: str | None = None
    label_key: str | None = None
    segment: str | None = None
    method: str | None = None
    quantile: int
    mean_return: float
    turnover: float | None = None
    asset_count: int


class FactorRelationRow(QueryModel):
    """表示一对输出在一个决策期的相关关系。"""

    decision_at: str
    stage: str
    left_output_key: str
    right_output_key: str
    overlap_count: int
    pearson: float | None
    spearman: float | None
    status: str
    date: str | None = None
    segment: str | None = None
    expected_asset_count: int | None = None


class FactorCombinationRow(QueryModel):
    """表示线性组合的一项逐格贡献。"""

    date: str
    decision_at: str
    instrument_id: str
    output_key: str
    component_key: str
    component_value: float | None
    component_status: str | None = None
    weight: float
    contribution: float
    fit_start: str | None = None
    fit_end: str | None = None
    fit_cutoff: str | None = None
    fit_period_count: int | None = None
    weight_method: str | None = None


class FactorEventRow(QueryModel):
    """表示事件研究中的一个事件或相对期统计。"""

    model_config = ConfigDict(extra="allow")

    event_id: str | None = None
    output_key: str | None = None


class FactorEventPathPoint(QueryModel):
    """表示完整冻结事件样本在一个相对期上的路径汇总。"""

    relative_period: int
    mean_path_return: float
    sample_count: int


class FactorEventSummary(QueryModel):
    """表示独立于明细分页计算的完整事件样本汇总。"""

    event_count: int
    benchmark_path: list[FactorEventPathPoint] = Field(default_factory=list)
    mean_forward_return: float | None = None
    median_forward_return: float | None = None
    positive_return_fraction: float | None = None
    trigger_grid_count: int
    observable_count: int
    overlap_policy: str
    statistics_scope: str = "完整冻结样本"
    path: list[FactorEventPathPoint] = Field(default_factory=list)
    timeline: list[dict[str, Any]] = Field(default_factory=list)


class FactorPlotContext(QueryModel):
    """由冻结声明核验的绘图切片，缺少收益标签时显式返回空值。"""

    output_key: str
    stage: str
    segment: str
    label_key: str | None


class FactorPlot(QueryModel):
    """各类图表共用身份和序列字段，诊断、组合和检验保留各自扩展字段。"""

    model_config = ConfigDict(extra="allow")
    kind: Literal[
        "quality",
        "values",
        "relations",
        "prediction",
        "prediction_series",
        "prediction_groups",
        "prediction_tests",
    ]
    context: FactorPlotContext
    dates: list[str]
    assets: list[str]
    series: list[dict[str, Any]]
    groups: list[dict[str, Any]]
    matrix: list[dict[str, Any]]
    histogram: list[dict[str, Any]]


class FactorRunView(QueryModel):
    """返回一个具名研究视图及稳定分页元数据。"""

    schema_version: Literal["2.0", "3.0"] = "2.0"
    run_id: str
    view: Literal[
        "summary",
        "values",
        "periods",
        "quantiles",
        "relations",
        "combination",
        "events",
        "plots",
    ]
    total_rows: int
    returned_rows: int
    offset: int
    limit: int
    statistics_scope: str
    sampling_rule: str
    summary: dict[str, Any] | None = None
    default_selection: dict[str, Any] | None = None
    scoreboard: list[dict[str, Any]] = Field(default_factory=list)
    plots: FactorPlot | None = None
    event_summary: FactorEventSummary | None = None
    values: list[FactorValueRow] = Field(default_factory=list)
    periods: list[FactorPeriodRow] = Field(default_factory=list)
    quantiles: list[FactorQuantileRow] = Field(default_factory=list)
    relations: list[FactorRelationRow] = Field(default_factory=list)
    combination: list[FactorCombinationRow] = Field(default_factory=list)
    events: list[FactorEventRow] = Field(default_factory=list)
