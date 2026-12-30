"""实验与部署共享的只读复盘响应；摘要有界，逐笔内容独立分页。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from qrs.strategy.decisions import DecisionRecord


class ActivityEvidence(BaseModel):
    """每类事实独立报告能力与缺失原因，完整范围才允许声明零事件。"""

    state: Literal[
        "complete", "observed", "not_recorded", "archived", "unavailable", "corrupt"
    ]
    reason: str | None = None


class ActivityItem(BaseModel):
    """已确定身份的决策、委托动作、逐笔成交或闭仓记录。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    event_id: str
    kind: Literal["decision", "order", "order_update", "fill", "closed_trade"]
    at: str | None
    session_date: str
    instrument_id: str | None = None
    side: Literal["buy", "sell"] | None = None
    quantity: float | None = None
    price: float | None = None
    status: str | None = None
    status_label: str | None = None
    status_scope: Literal["run_end"] | None = None
    processing_reason: str | None = None
    order_id: str | None = None
    client_order_id: str | None = None
    action: str | None = None
    action_label: str | None = None
    replaces_order_id: str | None = None
    decision_id: str | None = None
    decision: DecisionRecord | None = None
    recorded_metrics: dict[str, bool | int | float | str | None] = Field(
        default_factory=dict
    )
    execution_delay_seconds: float | None = None
    reference_price_offset: float | None = None
    position_effect: str | None = None
    execution_bar_open_at: str | None = None
    execution_bar_close_at: str | None = None
    time_precision: Literal["event", "bar"] | None = None
    scope: Literal["strategy", "account"] = "strategy"


class ActivityDay(BaseModel):
    """悬停可直接读取的日摘要，预览最多三条，完整明细另取。"""

    session_date: str
    decision_count: int | None
    order_count: int | None
    fill_count: int | None
    buy_count: int
    sell_count: int
    closed_trade_count: int
    account_fill_count: int
    account_marker: Literal["buy", "sell", "both"] | None = None
    portfolio_marker_count: int
    preview: list[ActivityItem]


class ActivityPoint(ActivityDay):
    """盘中事件落入真实观测区间，保留所属交易日供明细定位。"""

    date: str


class DecisionScoreColumn(BaseModel):
    """打分列以类型和原始因子名区分同名字段。"""

    key: str
    kind: Literal[
        "score",
        "raw",
        "rank",
        "contribution",
        "weight",
        "target",
        "gross_target",
        "selected",
        "budget",
        "component",
        "weighted",
        "first_price",
        "last_price",
        "position",
        "quantity",
    ]
    factor: str | None


class DecisionScores(BaseModel):
    """同一决策的完整候选及关联成交，成交可以发生在之后的交易日。"""

    decision_id: str
    decision_at: str
    columns: list[DecisionScoreColumn]
    scores: dict[str, dict[str, float | None]]
    fills: dict[str, list[ActivityItem]]


class ActivityResponse(BaseModel):
    """固定运行或观察代的窗口汇总及可选逐笔页。"""

    source_id: str
    revision: str
    scope: Literal["single", "portfolio", "unknown"]
    evidence: dict[str, ActivityEvidence]
    days: list[ActivityDay]
    points: list[ActivityPoint] = Field(default_factory=list)
    items: list[ActivityItem] = Field(default_factory=list)
    scorecards: list[DecisionScores] = Field(default_factory=list)
    total: int = 0
    next_cursor: int | None = None
