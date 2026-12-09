"""实现可手算核对的等权和逆波动率配置方法。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .contracts import AllocationConstraints, AllocationMethod, AllocationResult


def _validate_assets(assets: list[str], constraints: AllocationConstraints) -> None:
    """验证资产身份、唯一性和权重边界可行性。"""
    if not assets or len(set(assets)) != len(assets):
        raise ValueError("资产列表不能为空或重复")
    budget = constraints.gross_exposure
    if len(assets) * constraints.min_weight > budget + 1e-12:
        raise ValueError("最小权重使总预算不可行")
    if len(assets) * constraints.max_weight < budget - 1e-12:
        raise ValueError("最大权重使总预算不可行")


def _bounded_normalize(raw: pd.Series, constraints: AllocationConstraints) -> pd.Series:
    """把正权重投影到简单上下界与总敞口约束。"""
    if (raw < 0).any() or not np.isfinite(raw).all() or float(raw.sum()) <= 0:
        raise ValueError("原始配置权重必须是有限非负数且合计为正")
    weights = raw / float(raw.sum()) * constraints.gross_exposure
    for _ in range(len(weights) + 1):
        clipped = weights.clip(constraints.min_weight, constraints.max_weight)
        difference = constraints.gross_exposure - float(clipped.sum())
        if abs(difference) <= 1e-10:
            return clipped
        if difference > 0:
            free = clipped < constraints.max_weight - 1e-12
        else:
            free = clipped > constraints.min_weight + 1e-12
        if not free.any():
            break
        capacity = raw.loc[free]
        if float(capacity.sum()) <= 0:
            capacity = pd.Series(1.0, index=capacity.index)
        weights = clipped
        weights.loc[free] += difference * capacity / float(capacity.sum())
    raise RuntimeError("权重投影无法满足预算和边界")


def equal_weights(
    assets: list[str], constraints: AllocationConstraints | None = None
) -> AllocationResult:
    """在所有有效资产之间分配相同权重。"""
    parsed = constraints or AllocationConstraints()
    _validate_assets(assets, parsed)
    weights = _bounded_normalize(pd.Series(1.0, index=assets), parsed)
    return AllocationResult(
        method=AllocationMethod.EQUAL_WEIGHT,
        weights={str(key): float(value) for key, value in weights.items()},
        cash_weight=parsed.cash_weight,
        status="optimal",
        observation_count=0,
    )


def inverse_volatility_weights(
    returns: pd.DataFrame,
    constraints: AllocationConstraints | None = None,
) -> AllocationResult:
    """按样本波动率倒数分配权重并拒绝退化资产。"""
    parsed = constraints or AllocationConstraints()
    if returns.empty or returns.isna().any().any():
        raise ValueError("逆波动率需要非空且完整的收益矩阵")
    _validate_assets([str(column) for column in returns.columns], parsed)
    volatility = returns.std(ddof=1)
    if (volatility <= 0).any() or not np.isfinite(volatility).all():
        raise ValueError("逆波动率输入包含零波动或非法资产")
    weights = _bounded_normalize(1.0 / volatility, parsed)
    portfolio_returns = returns @ weights
    return AllocationResult(
        method=AllocationMethod.INVERSE_VOLATILITY,
        weights={str(key): float(value) for key, value in weights.items()},
        cash_weight=parsed.cash_weight,
        status="optimal",
        observation_count=len(returns),
        expected_return=float(portfolio_returns.mean()),
        expected_risk=float(portfolio_returns.std(ddof=1)),
        diagnostics={"asset_volatility": volatility.to_dict()},
    )
