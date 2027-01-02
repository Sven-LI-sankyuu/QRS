"""所属业务的只读响应合同，保存可查询的事实及缺失信息。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from qrs.contracts import QueryModel


class PosthocPerformance(QueryModel):
    """仅供展示和排序。原实验仍按冻结口径核验。"""

    periods_per_year: int
    annual_risk_free_rate: float
    annual_return: float | None = None
    sharpe_ratio: float | None = None
    sortino_ratio: float | None = None
    calmar_ratio: float | None = None
    undefined: dict[str, str] = Field(default_factory=dict)


class MetricSummary(QueryModel):
    """保存列表与比较页面需要的公共绩效指标。"""

    currency: str | None = None
    total_days: int | None = None
    posthoc: PosthocPerformance | None = None
    end_balance: float | None = None
    total_return: float | None = None
    total_net_pnl: float | None = None
    annual_return: float | None = None
    benchmark_total_return_percent: float | None = None
    excess_total_return_percent: float | None = None
    sharpe_ratio: float | None = None
    native_sharpe_ratio: float | None = None
    sortino_ratio: float | None = None
    calmar_ratio: float | None = None
    max_ddpercent: float | None = None
    native_max_ddpercent: float | None = None
    periods_per_year: int | None = None
    total_turnover: float | None = None
    daily_turnover: float | None = None
    cumulative_turnover_ratio_percent: float | None = None
    average_daily_turnover_ratio_percent: float | None = None
    annualized_turnover_ratio_percent: float | None = None
    total_commission: float | None = None
    total_fees: float | None = None
    daily_commission: float | None = None
    total_slippage: float | None = None
    daily_slippage: float | None = None
    total_transaction_cost: float | None = None
    transaction_cost_ratio_percent: float | None = None
    total_trade_count: int | None = None
    completed_trade_count: int | None = None
    daily_trade_count: float | None = None
    maximum_sector_market_value_fraction: float | None = None
    maximum_sector_open_risk_fraction: float | None = None
    annual_risk_free_rate: float | None = None
    start_date: str | None = None
    end_date: str | None = None
    evaluation_periods: dict[str, Any] = Field(default_factory=dict)
    annual_returns: dict[str, float] = Field(default_factory=dict)


class ExecutionSummary(QueryModel):
    """描述同一参数方案的一次底层执行记录。"""

    run_id: str
    status: str
    created_at: str
    finished_at: str | None = None
    retry_of: str | None = None
    error: str | None = None
    failure_stage: str | None = None
    artifact_state: str | None = None
    rehydrate_error: str | None = None


class ParameterVariantSummary(QueryModel):
    """把一份解析后配置及其执行投影为人类可读参数方案。"""

    variant_key: str
    parameters: dict[str, Any]
    status: str
    result_run_id: str | None = None
    metrics: MetricSummary | None = None
    validation_sharpe_ratio: float | None = None
    research_metric: float | None = None
    research_sample_count: int | None = None
    selection_reason: str | None = None
    research_output_keys: list[str] = Field(default_factory=list)
    is_representative: bool = False
    executions: list[ExecutionSummary] = Field(default_factory=list)


class ExperimentSummary(QueryModel):
    """描述实验结果列表中的一项 Experiment。"""

    experiment_id: str
    name: str
    hypothesis: str
    selected_engine: str | None = None
    strategy_id: str | None
    strategy_name: str
    strategy_functional_kind: str | None
    strategy_business_family: str | None = None
    mode: str
    status: str
    created_at: str
    source_id: str
    dataset_id: str
    dataset_revision: str | None
    universe_revision: str | None = None
    start: str
    end_exclusive: str
    symbol_count: int | None
    integrity_status: str = "ok"
    integrity_error: str | None = None
    group: str | None = None
    tags: list[str] = Field(default_factory=list)
    research_preview: list[dict[str, Any]] = Field(default_factory=list)
    research_preview_error: str | None = None
    parameters_summary: dict[str, Any] = Field(default_factory=dict)
    symbols: list[str] = Field(default_factory=list)
    variant_count: int
    completed_variant_count: int | None
    failed_variant_count: int | None
    selection_status: Literal[
        "single",
        "selection_pending",
        "automatic",
        "manual_required",
        "browser_default",
        "unavailable",
        "legacy_warning",
    ]
    selection: dict[str, Any] | None = None
    research_targets: list[str] = Field(default_factory=list)
    compatibility_warnings: list[str] = Field(default_factory=list)
    representative_variant: ParameterVariantSummary | None = None
    browser_variant: ParameterVariantSummary | None = None


class ExperimentFactorReference(QueryModel):
    """提供当前可访问因子详情的轻量导航身份。"""

    factor_id: str
    name: str


class ExperimentDetail(ExperimentSummary):
    """返回冻结研究合同、参数方案和执行记录。"""

    description: str | None = None
    factors: list[ExperimentFactorReference] = Field(default_factory=list)
    strategy_detail_available: bool = True
    plugin_snapshot: str | None = None
    code_revision: str
    data: dict[str, Any]
    strategy_parameters: dict[str, Any]
    parameter_space: dict[str, list[Any]]
    portfolio: dict[str, Any] | None
    cost: dict[str, Any] | None
    execution: dict[str, Any] | None
    evaluation: dict[str, Any] | None = None
    performance: dict[str, Any] | None
    engine: dict[str, Any] = Field(default_factory=dict)
    selection: dict[str, Any] | None = None
    variants: list[ParameterVariantSummary]


class ComparisonCurvePoint(QueryModel):
    """表示一条归一化净值和回撤时序中的一个点。"""

    date: str
    equity: float
    cumulative_return_percent: float
    drawdown_percent: float


class ComparisonItem(QueryModel):
    """描述跨 Experiment 比较中的一个代表参数方案。"""

    experiment_id: str
    experiment_name: str
    strategy_id: str | None
    strategy_name: str
    mode: str
    selection_status: str
    variant: ParameterVariantSummary
    engine: dict[str, Any] = Field(default_factory=dict)
    curve: list[ComparisonCurvePoint]
    curve_basis: (
        Literal["realized_balance", "daily_equity", "mt5_daily_equity"] | None
    ) = None
    selection: dict[str, Any] | None = None
    research_targets: list[str] = Field(default_factory=list)
    compatibility_warnings: list[str] = Field(default_factory=list)


class ResultComparison(QueryModel):
    """返回可比性审计、指标矩阵和同步曲线所需数据。"""

    overlap_start: str | None = None
    overlap_end: str | None = None
    comparable: bool
    differences: list[str]
    items: list[ComparisonItem]
