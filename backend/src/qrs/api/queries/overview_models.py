"""所属业务的只读响应合同，保存可查询的事实及缺失信息。"""

from __future__ import annotations

from typing import Any, Literal

from qrs.contracts import QueryModel


class RecentStrategySummary(QueryModel):
    """保存首页近期策略表真正展示的字段。"""

    strategy_id: str
    name: str
    description: str
    strategy_functional_kind: str
    experiment_count: int | None
    last_experiment_at: str | None = None
    backtest_engines: list[str]
    deployment_count: int | None


class RecentExperimentSummary(QueryModel):
    """保存首页近期实验表真正展示的字段。"""

    experiment_id: str
    name: str
    hypothesis: str
    strategy_id: str | None
    strategy_name: str
    status: str
    created_at: str


class OverviewExperiment(RecentExperimentSummary):
    """保留代表方案的真实指标、冻结范围与统计预览。"""

    engine: str
    scope: str
    total_return: float | None
    max_ddpercent: float | None
    sharpe_ratio: float | None
    research_targets: list[str]
    research_preview: list[dict[str, Any]]
    result_note: str | None
    trend: list[tuple[str, float | None]] = []
    trend_horizon: int | None = None
    guide_example: bool = False


class OverviewAlert(QueryModel):
    """统一首页提醒与跳转目标，来源保留真实故障身份。"""

    severity: Literal["error", "warning"]
    source: str
    title: str
    detail: str
    target_path: str
    code: str | None = None
    pending_count: int | None = None
    issue_id: str
    occurrence: str
    cause_id: str | None = None
    last_probe_at: str | None = None
    related_path: str | None = None
    phase: Literal["current", "review", "history"] = "current"
    condition: str = "open"
    started_at: str | None = None
    checked_at: str | None = None
    ended_at: str | None = None
    evidence: list[str] = []
    action: str | None = None
    members: list[str] = []


class OverviewDeployment(QueryModel):
    """部署首页摘要省略账户标识、扩展明细和历史数组。"""

    deployment_id: str
    name: str
    environment: Literal["paper", "live"]
    strategy_id: str | None
    strategy_name: str
    lifecycle: Literal["active", "paused", "ended"]
    execution_gate: Literal["armed", "disarmed", "blocked"]
    health: Literal["ok", "degraded", "stale", "offline"]
    latest_equity: float | None
    change_percent: float | None
    return_verified: bool
    return_session_date: str | None = None
    currency: str
    latest_fact_at: str | None
    first_issue: str | None


class OverviewFactor(QueryModel):
    """近期因子仅保留研究活动与定义摘要。"""

    factor_id: str
    name: str
    description: str
    primary_kind: str
    themes: list[str]
    research_count: int
    latest_research_at: str | None


class OverviewCounts(QueryModel):
    """使用数据库聚合与登记定义统计全局资产。"""

    strategies: int | None
    factors: int | None
    backtest_experiments: int | None
    factor_experiments: int | None
    paper_deployments: int | None
    live_deployments: int | None
    deployment_issues: int | None
    active_paper: int | None = None
    active_live: int | None = None
    completed_backtests: int | None = None
    research_feeds: int | None = None
    latest_feed_at: str | None = None
    datasets: int | None
    dataset_versions: int | None
    audited_datasets: int | None


class OverviewMarket(QueryModel):
    """看盘时效直接复用会话查询的事实。"""

    market: Literal["cn", "us", "commodities"]
    last_published_session: str | None
    target_session: str | None
    lagging: bool


class OverviewJobs(QueryModel):
    """最近二十项数据作业的当前阶段计数。"""

    total: int
    succeeded: int
    failed: int


class OverviewInfrastructure(QueryModel):
    """三市场发布摘要与有界作业统计。"""

    markets: list[OverviewMarket]
    data_jobs: OverviewJobs | None


class OverviewSummary(QueryModel):
    """保存首页所需计数、状态和有界的近期研究。"""

    strategy_count: int | None
    experiment_count: int | None
    dataset_count: int | None
    generated_at: str
    counts: OverviewCounts
    errors: dict[str, str] = {}
    alerts: list[OverviewAlert]
    deployments: list[OverviewDeployment]
    recent_strategies: list[RecentStrategySummary]
    recent_experiments: list[RecentExperimentSummary]
    recent_backtest_experiments: list[OverviewExperiment]
    recent_factor_experiments: list[OverviewExperiment]
    recent_factors: list[OverviewFactor]
    infrastructure: OverviewInfrastructure
