"""定义资产配置和账户级组合共用的严格合同。"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AllocationMethod(StrEnum):
    """列出稳定支持的首批资产配置方法。"""

    EQUAL_WEIGHT = "equal_weight"
    INVERSE_VOLATILITY = "inverse_volatility"
    MINIMUM_VARIANCE = "minimum_variance"
    RISK_BUDGETING = "risk_budgeting"
    HRP = "hrp"
    MEAN_VARIANCE = "mean_variance"


class AllocationConstraints(BaseModel):
    """冻结优化器必须满足的权重、现金和换手限制。"""

    model_config = ConfigDict(extra="forbid")

    min_weight: float = Field(default=0.0, ge=0, le=1)
    max_weight: float = Field(default=1.0, gt=0, le=1)
    gross_exposure: float = Field(default=1.0, gt=0, le=1)
    cash_weight: float = Field(default=0.0, ge=0, lt=1)
    max_turnover: float | None = Field(default=None, gt=0, le=2)
    transaction_cost: float = Field(default=0.0, ge=0, le=0.1)
    l2_regularization: float = Field(default=1e-4, ge=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> AllocationConstraints:
        """保证上下界和总投资预算具有可行关系。"""
        if self.min_weight > self.max_weight:
            raise ValueError("min_weight 不能大于 max_weight")
        if self.gross_exposure + self.cash_weight > 1.0 + 1e-12:
            raise ValueError("总敞口与现金权重之和不能超过 1")
        return self


class AllocationResult(BaseModel):
    """保存一次资产配置结果及可审计求解诊断。"""

    model_config = ConfigDict(extra="forbid")

    method: AllocationMethod
    weights: dict[str, float]
    cash_weight: float
    status: str
    observation_count: int
    expected_return: float | None = None
    expected_risk: float | None = None
    turnover: float | None = None
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class StrategyTarget(BaseModel):
    """表示账户级 Portfolio 消费的一条策略资产目标。"""

    model_config = ConfigDict(extra="forbid")

    decision_at: datetime
    effective_at: datetime
    expires_at: datetime | None = None
    strategy_id: str
    instrument_id: str
    target_weight: float = Field(ge=-1, le=1)
    confidence: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_timing(self) -> StrategyTarget:
        """要求目标时间带时区，且生效时刻不早于决策时刻。"""
        if self.decision_at.tzinfo is None or self.effective_at.tzinfo is None:
            raise ValueError("StrategyTarget 时间必须包含时区")
        if self.effective_at < self.decision_at:
            raise ValueError("effective_at 不能早于 decision_at")
        if self.expires_at is not None and (
            self.expires_at.tzinfo is None or self.expires_at <= self.effective_at
        ):
            raise ValueError("expires_at 必须含时区且晚于 effective_at")
        if not self.strategy_id or not self.instrument_id:
            raise ValueError("StrategyTarget 身份不能为空")
        return self
