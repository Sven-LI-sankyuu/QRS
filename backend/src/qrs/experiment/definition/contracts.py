"""冻结实验条件、执行配置、费用模型与运行事实。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from qrs.brokers.contracts import BrokerSymbolSpec
from qrs.contracts import JsonValue, RunMode, StrictModel
from qrs.data.assets.contracts import (
    ExecutableDatasetRef,
    ExperimentDatasetRef,
    ExternalDatasetRef,
    FredResearchRef,
    PlannedExternalDatasetRef,
)


class RunStatus(StrEnum):
    """Run 状态机允许出现的状态。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CostConfig(StrictModel):
    """定义回测使用的费用与滑点假设。"""

    commission_rate: float = Field(default=0.0005, ge=0, le=0.1)
    slippage: float = Field(default=0.01, ge=0)


class PortfolioConfig(StrictModel):
    """定义交易研究的资金、敞口和融资能力。"""

    capital: float = Field(default=1_000_000, gt=0)
    gross_exposure: float = Field(default=0.9, gt=0, le=10)
    max_net_exposure: float = Field(default=1.0, ge=0, le=10)
    allow_short: bool = False
    allow_financing: bool = False
    financing_limit: float = Field(default=0.0, ge=0)
    annual_financing_rate: float = Field(default=0.0, ge=0, le=1)
    annual_borrow_rate: float | None = Field(default=None, ge=0, le=1)
    sizing_basis: Literal["initial_capital", "current_equity"] = "initial_capital"
    gap_budget_policy: Literal["reject"] = "reject"

    @model_validator(mode="after")
    def validate_execution_capabilities(self) -> PortfolioConfig:
        """要求融资和做空假设具备完整且一致的合同。"""
        if not self.allow_financing and (
            self.financing_limit > 0 or self.annual_financing_rate > 0
        ):
            raise ValueError("未允许融资时不能声明融资限额或成本")
        if self.allow_short and self.annual_borrow_rate is None:
            raise ValueError("允许做空时必须声明 annual_borrow_rate")
        if not self.allow_short and self.annual_borrow_rate is not None:
            raise ValueError("未允许做空时不能声明借券成本")
        return self


class ExecutionConfig(StrictModel):
    """定义品种乘数和最小价格跳动。"""

    contract_size: float = Field(default=1, gt=0)
    price_tick: float = Field(default=0.01, gt=0)

    contract: BrokerSymbolSpec | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    def require_strategy_units(self, strategy):
        """只有明确接收冻结合约的事件模板可以使用非整股数量。"""
        if self.contract is None:
            return self.require_stock_units()
        spec = self.contract
        if (
            not getattr(strategy, "supports_linear_contract", False)
            or not hasattr(strategy, "run_sparse_backtest")
            or float(spec.contract_size) != self.contract_size
            or float(spec.price_tick) != self.price_tick
            or spec.currency != "USD"
            or spec.binance
            or spec.arca_segments
            or spec.initial_margin_rate is not None
            or spec.maintenance_margin_rate is not None
        ):
            raise ValueError("策略或全额现金回放与冻结合约不符")

    def require_stock_units(self) -> None:
        """拒绝未实现按非单位乘数定仓和核对现金的股票回测。"""
        if self.contract_size != 1:
            raise ValueError("股票回测要求 execution.contract_size=1，仓位以股为单位")


class EvaluationConfig(StrictModel):
    """定义研究期内连续且互不重叠的样本分段。"""

    training_end_exclusive: date
    validation_end_exclusive: date

    def validate_against(self, data: ExperimentDatasetRef) -> None:
        """保证训练、验证和最终观察区间均非空且位于 Dataset 区间内。"""
        if not (
            data.start
            < self.training_end_exclusive
            < self.validation_end_exclusive
            < data.end_exclusive
        ):
            raise ValueError(
                "样本分段必须满足 data.start < training_end_exclusive < "
                "validation_end_exclusive < data.end_exclusive"
            )


class PerformanceConfig(StrictModel):
    """冻结绩效评价使用的无风险收益率和每年观测期数量。"""

    annual_risk_free_rate: float = Field(default=0.02, ge=-0.2, le=1.0)
    periods_per_year: int | None = Field(default=None, ge=1, le=100_000)


class ResearchSelectionConfig(StrictModel):
    """引用声明的横截面验证指标，样本单位为有效相关期数。"""

    output_key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    stage: Literal["raw", "processed", "combined"]
    label_key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    metric: Literal["mean_ic", "mean_rank_ic"]
    direction: Literal["maximize", "minimize"]
    min_samples: int = Field(ge=1)


class BacktestSelectionConfig(StrictModel):
    """按验证段主指标和预先冻结的账户约束选择回测方案。"""

    metric: Literal[
        "validation_sharpe_ratio",
        "validation_total_return_percent",
    ] = "validation_sharpe_ratio"
    minimum_validation_return_percent: float = Field(default=0, ge=0)
    minimum_validation_sharpe_ratio: float = Field(default=0, ge=0)
    maximum_max_drawdown_percent: float | None = Field(default=None, gt=0, le=100)
    minimum_completed_trade_count: int | None = Field(default=None, ge=1)
    maximum_transaction_cost_ratio_percent: float | None = Field(default=None, gt=0)
    maximum_sector_market_value_fraction: float | None = Field(default=None, gt=0, le=1)
    maximum_sector_open_risk_fraction: float | None = Field(default=None, gt=0, le=1)


class ExperimentInput[DataRef: ExperimentDatasetRef = ExecutableDatasetRef](
    StrictModel
):
    """表示仓库 YAML 中尚未注册的实验创建输入。"""

    name: str = Field(min_length=1, pattern=r"\S")
    hypothesis: str = Field(
        min_length=1,
        pattern=r"\S",
        description="独立说明研究对象、预期关系及比较目标，核心内容保留在正文。",
    )
    description: str = Field(
        min_length=1,
        pattern=r"\S",
        description=(
            "注册前填写完整研究思路：背景、机制依据、方案与样本选择、参数理由、"
            "对照与判断方法、限制及可能否定假设的结果；正文自包含并保留段落。"
        ),
    )
    strategy_id: str | None = Field(default=None, min_length=1, pattern=r"^\S+$")
    factor_research: dict[str, JsonValue] | None = None
    engine: str | None = Field(default=None, min_length=1)
    group: str | None = Field(default=None, min_length=1)
    tags: list[str] = Field(default_factory=list)
    data: DataRef
    auxiliary_fred: FredResearchRef | None = None
    strategy_parameters: dict[str, JsonValue] = Field(default_factory=dict)
    parameter_space: dict[str, list[JsonValue]] = Field(default_factory=dict)
    portfolio: PortfolioConfig | None = None
    cost: CostConfig | None = None
    execution: ExecutionConfig | None = None
    evaluation: EvaluationConfig | None = None
    performance: PerformanceConfig | None = None
    selection: ResearchSelectionConfig | BacktestSelectionConfig | None = None
    mode: RunMode = RunMode.BACKTEST

    @field_validator("data", mode="before")
    @classmethod
    def default_daily_availability(cls, value: object) -> object:
        """新创建输入采用日频收盘假设，历史冻结合同保留原时间语义。"""
        if (
            cls is ExperimentInput
            and isinstance(value, dict)
            and value.get("frequency", "1d") == "1d"
        ):
            return {"availability_policy": "session_close", **value}
        return value

    @model_validator(mode="after")
    def validate_parameter_space(self) -> Self:
        """拒绝空搜索维度和当前尚未接通的交易模式。"""
        if (self.strategy_id is None) != (self.factor_research is not None):
            raise ValueError("实验必须选择一个策略或一份独立因子研究规格")
        if self.factor_research is not None and (
            self.mode is not RunMode.RESEARCH or self.strategy_parameters
        ):
            raise ValueError("独立因子评价要求 research 模式及专属因子研究参数")
        if self.mode is RunMode.RESEARCH and self.engine is not None:
            raise ValueError("因子统计研究不使用回测引擎")
        empty = [name for name, values in self.parameter_space.items() if not values]
        if empty:
            raise ValueError(f"参数搜索维度不能为空: {empty}")
        if self.mode in {RunMode.PAPER, RunMode.LIVE}:
            raise ValueError("Paper/Live 尚未配置 Gateway")
        if isinstance(self.data, (ExternalDatasetRef, PlannedExternalDatasetRef)):
            if not issubclass(type(self), ExperimentContract):
                raise ValueError("外部回测须通过专用登记或标准包入口")
            if self.mode is not RunMode.BACKTEST or any(
                (
                    self.parameter_space,
                    self.auxiliary_fred,
                    self.portfolio,
                    self.cost,
                    self.execution,
                    self.evaluation,
                    self.selection,
                )
            ):
                raise ValueError("外部回测只接受一份固定参数的配置")
            return self
        if self.mode is RunMode.BACKTEST and (
            self.portfolio is None or self.cost is None or self.execution is None
        ):
            raise ValueError("backtest 必须冻结 portfolio、cost 和 execution")
        if self.mode is RunMode.RESEARCH and any(
            item is not None
            for item in (self.portfolio, self.cost, self.execution, self.performance)
        ):
            raise ValueError("research 不接受资金、成本、交易执行或账户绩效配置")
        invalid_backtest_selection = (
            self.mode is RunMode.BACKTEST
            and self.selection is not None
            and not isinstance(self.selection, BacktestSelectionConfig)
        )
        if invalid_backtest_selection:
            raise ValueError("backtest 只接受类型化账户选择规则")
        if self.mode is RunMode.RESEARCH and isinstance(
            self.selection, BacktestSelectionConfig
        ):
            raise ValueError("research 不接受回测账户选择规则")
        if self.auxiliary_fred is not None and self.mode is not RunMode.RESEARCH:
            raise ValueError("本期 FRED 辅助引用只开放纯研究模式")
        if self.evaluation is not None:
            self.evaluation.validate_against(self.data)
        return self


class ExperimentContract(ExperimentInput[ExperimentDatasetRef]):
    """表示注册后冻结且不可修改的实验合同。"""

    mt5: None = Field(
        default=None,
        exclude=True,
        description="早期 3.0 冻结文件中的空占位。只接受空值，新文件不写入。",
    )
    description: str | None = Field(  # type: ignore[assignment]
        default=None,
        min_length=1,
        pattern=r"\S",
        description="冻结的实验动机；历史合同允许缺失，创建输入强制填写。",
    )
    schema_version: Literal["3.0"] = "3.0"
    experiment_id: str
    created_at: datetime
    code_revision: str
    code_snapshot: str | None = None
    reproducibility: Literal["git_commit", "source_snapshot", "limited"] = "limited"
    source_config: str
    resolved_variants: list[dict[str, JsonValue]] = Field(default_factory=list)
    research_specifications: list[dict[str, JsonValue]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_frozen_variants(self) -> ExperimentContract:
        """新版本必须冻结所有方案且使用具名选择引用。"""
        if not self.resolved_variants:
            raise ValueError("3.0 合同必须保存 resolved_variants")
        if self.research_specifications and (
            len(self.research_specifications) != len(self.resolved_variants)
        ):
            raise ValueError("研究规格必须与冻结参数方案逐一对应")
        return self


class ResolvedRunConfig(StrictModel):
    """保存真正送入运行引擎的完整配置。"""

    mt5: None = Field(
        default=None, exclude=True, description="早期 3.0 运行记录的空占位。"
    )
    schema_version: Literal["3.0"] = "3.0"
    experiment_id: str
    engine: str | None = None
    strategy_id: str | None = Field(default=None, min_length=1, pattern=r"^\S+$")
    mode: RunMode
    code_revision: str
    data: ExperimentDatasetRef
    auxiliary_fred: FredResearchRef | None = None
    strategy_parameters: dict[str, JsonValue]
    portfolio: PortfolioConfig | None = None
    cost: CostConfig | None = None
    execution: ExecutionConfig | None = None
    evaluation: EvaluationConfig | None = None
    performance: PerformanceConfig | None = None
    selection: ResearchSelectionConfig | BacktestSelectionConfig | None = None
    random_seed: int = 0
    research_specification: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def validate_external_origin(self) -> ResolvedRunConfig:
        """校验 Run 的外部来源与回测模式。"""
        if (
            isinstance(self.data, (ExternalDatasetRef, PlannedExternalDatasetRef))
            and self.mode is not RunMode.BACKTEST
        ):
            raise ValueError("外部 Run 须使用 backtest 模式")
        return self


class RunRecord(StrictModel):
    """保存 Run 身份、状态、最终配置和诊断。"""

    schema_version: Literal["1.0"] = "1.0"
    run_id: str
    experiment_id: str
    strategy_id: str | None = Field(default=None, min_length=1, pattern=r"^\S+$")
    status: RunStatus
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    resolved_config: ResolvedRunConfig
    retry_of: str | None = None
    error: str | None = None
    failure_stage: str | None = None
    trade_diagnostic: dict[str, object] | None = None
    artifact_profile: Literal["full", "compact"] = "full"

    @model_validator(mode="after")
    def validate_ownership(self) -> RunRecord:
        """运行记录与解析配置必须声明同一实验和同一策略。"""
        if isinstance(self.resolved_config.data, PlannedExternalDatasetRef):
            raise ValueError("事前登记还须取得实际外部证据才能生成 Run")
        if self.experiment_id != self.resolved_config.experiment_id:
            raise ValueError("Run 与 resolved_config 的 experiment_id 不一致")
        if self.strategy_id != self.resolved_config.strategy_id:
            raise ValueError("Run 与 resolved_config 的 strategy_id 不一致")
        return self

    @classmethod
    def pending(cls, run_id: str, config: ResolvedRunConfig) -> RunRecord:
        """创建一个新的待运行事实。"""
        return cls(
            run_id=run_id,
            experiment_id=config.experiment_id,
            strategy_id=config.strategy_id,
            status=RunStatus.PENDING,
            created_at=datetime.now(UTC),
            resolved_config=config,
        )
