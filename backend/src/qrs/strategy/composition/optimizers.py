"""通过窄适配边界调用 skfolio 的稳定组合优化实现。"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .allocators import equal_weights, inverse_volatility_weights
from .contracts import AllocationConstraints, AllocationMethod, AllocationResult


def _validated_returns(returns: pd.DataFrame) -> pd.DataFrame:
    """验证优化器收益矩阵并统一列名和数值类型。"""
    if returns.empty or len(returns) < 3 or returns.shape[1] < 2:
        raise ValueError("组合优化至少需要三个时期和两个资产")
    if returns.isna().any().any():
        raise ValueError("组合优化不接受含缺失值的收益矩阵")
    result = returns.astype(float).copy()
    result.columns = [str(column) for column in result.columns]
    if not np.isfinite(result.to_numpy()).all():
        raise ValueError("组合优化输入包含无穷值")
    return result


def _turnover(weights: pd.Series, previous: dict[str, float] | None) -> float | None:
    """计算相对上一期权重的单边换手。"""
    if previous is None:
        return None
    prior = pd.Series(previous, dtype=float).reindex(weights.index, fill_value=0.0)
    return float((weights - prior).abs().sum() / 2.0)


def optimize_weights(
    method: AllocationMethod,
    returns: pd.DataFrame,
    constraints: AllocationConstraints | None = None,
    previous_weights: dict[str, float] | None = None,
) -> AllocationResult:
    """执行一种已注册配置方法，求解失败时原样暴露异常。"""

    parsed = constraints or AllocationConstraints()
    matrix = _validated_returns(returns)
    assets = list(matrix.columns)
    if method is AllocationMethod.EQUAL_WEIGHT:
        return equal_weights(assets, parsed)
    if method is AllocationMethod.INVERSE_VOLATILITY:
        return inverse_volatility_weights(matrix, parsed)

    from skfolio.measures import RiskMeasure
    from skfolio.moments import ShrunkCovariance
    from skfolio.optimization import (
        HierarchicalRiskParity,
        MeanRisk,
        ObjectiveFunction,
        RiskBudgeting,
    )
    from skfolio.prior import EmpiricalPrior

    previous = (
        np.asarray([previous_weights.get(asset, 0.0) for asset in assets])
        if previous_weights is not None
        else None
    )
    prior = EmpiricalPrior(covariance_estimator=ShrunkCovariance(shrinkage=0.1))
    common: dict[str, Any] = {
        "min_weights": parsed.min_weight,
        "max_weights": parsed.max_weight,
        "transaction_costs": parsed.transaction_cost,
        "previous_weights": previous,
        "raise_on_failure": True,
    }
    if method is AllocationMethod.MINIMUM_VARIANCE:
        model: Any = MeanRisk(
            objective_function=ObjectiveFunction.MINIMIZE_RISK,
            risk_measure=RiskMeasure.VARIANCE,
            prior_estimator=prior,
            budget=parsed.gross_exposure,
            max_turnover=parsed.max_turnover,
            l2_coef=parsed.l2_regularization,
            **common,
        )
    elif method is AllocationMethod.MEAN_VARIANCE:
        model = MeanRisk(
            objective_function=ObjectiveFunction.MAXIMIZE_UTILITY,
            risk_measure=RiskMeasure.VARIANCE,
            risk_aversion=1.0,
            prior_estimator=prior,
            budget=parsed.gross_exposure,
            max_turnover=parsed.max_turnover,
            l2_coef=parsed.l2_regularization,
            **common,
        )
    elif method is AllocationMethod.RISK_BUDGETING:
        if abs(parsed.gross_exposure - 1.0) > 1e-12:
            raise ValueError("RiskBudgeting 当前要求 gross_exposure=1")
        model = RiskBudgeting(
            risk_measure=RiskMeasure.VARIANCE,
            prior_estimator=prior,
            **common,
        )
    elif method is AllocationMethod.HRP:
        if abs(parsed.gross_exposure - 1.0) > 1e-12:
            raise ValueError("HRP 当前要求 gross_exposure=1")
        model = HierarchicalRiskParity(
            risk_measure=RiskMeasure.VARIANCE,
            prior_estimator=prior,
            **common,
        )
    else:
        raise ValueError(f"未知资产配置方法: {method}")
    model.fit(matrix)
    weights = pd.Series(np.asarray(model.weights_, dtype=float), index=assets)
    if not np.isfinite(weights).all():
        raise RuntimeError(f"{method} 返回非法权重")
    numerical_zero = (weights < 0) & (weights >= parsed.min_weight - 1e-7)
    weights = weights.mask((weights.abs() < 1e-10) | numerical_zero, 0.0)
    if (weights < parsed.min_weight - 1e-7).any() or (
        weights > parsed.max_weight + 1e-7
    ).any():
        raise RuntimeError(f"{method} 权重违反上下界")
    if abs(float(weights.sum()) - parsed.gross_exposure) > 1e-5:
        raise RuntimeError(f"{method} 权重总和不满足总敞口")
    portfolio_returns = matrix @ weights
    problem_values = getattr(model, "problem_values_", None) or {}
    return AllocationResult(
        method=method,
        weights={str(key): float(value) for key, value in weights.items()},
        cash_weight=parsed.cash_weight,
        status="optimal",
        observation_count=len(matrix),
        expected_return=float(portfolio_returns.mean()),
        expected_risk=float(portfolio_returns.std(ddof=1)),
        turnover=_turnover(weights, previous_weights),
        diagnostics={
            "covariance_estimator": "shrunk_covariance_0.1",
            "problem_values": {
                str(key): float(value)
                for key, value in problem_values.items()
                if np.asarray(value).size == 1
            },
        },
    )
