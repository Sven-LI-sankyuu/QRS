"""所属业务的只读响应合同，保存可查询的事实及缺失信息。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from qrs.contracts import QueryModel
from qrs.experiment.query.models import ExperimentSummary


class StrategySummary(QueryModel):
    """描述策略目录和概览页所需信息。"""

    strategy_id: str
    name: str
    description: str
    strategy_functional_kind: str
    strategy_business_family: str | None = None
    compatibility: dict[str, list[str]]
    data_requirements: list[str]
    default_parameters: dict[str, Any]
    backtest_engines: tuple[Literal["vnpy", "mt5", "qrs_parity"], ...]
    experiment_count: int = 0
    completed_run_count: int = 0
    failed_run_count: int = 0
    last_experiment_at: str | None = None


class StrategyDetail(StrategySummary):
    """增加参数 Schema 和关联实验摘要。"""

    definition_version: str | None = None

    parameter_schema: dict[str, Any]
    experiments: list[ExperimentSummary]

    deployments: list[dict[str, Any]] = Field(default_factory=list)
