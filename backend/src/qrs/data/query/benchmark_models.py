"""所属业务的只读响应合同，保存可查询的事实及缺失信息。"""

from __future__ import annotations

from pydantic import Field

from qrs.contracts import QueryModel


class BenchmarkPoint(QueryModel):
    """表示一条基准累计收益与回撤时序中的一个观测。"""

    date: str
    cumulative_return_percent: float
    drawdown_percent: float


class BenchmarkOverlay(QueryModel):
    """描述可叠加到实验结果图上的一项版本化基准。"""

    benchmark_id: str
    name: str
    upstream_symbol: str
    instrument_name: str
    relationship: str
    asset_class: str
    market: str
    calendar: str
    currency: str
    timezone: str
    freshness_lag_sessions: int
    known_market_closures: list[str]
    source_id: str
    dataset_id: str
    revision: str | None = None
    available: bool
    unavailable_reason: str | None = None
    points: list[BenchmarkPoint] = Field(default_factory=list)
