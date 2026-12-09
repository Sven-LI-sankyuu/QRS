"""把多个独立策略目标合成为唯一账户目标并保留贡献。"""

from __future__ import annotations

from collections import defaultdict
from typing import Literal

from .contracts import StrategyTarget


def aggregate_strategy_targets(
    targets: list[StrategyTarget],
    strategy_budgets: dict[str, float],
    *,
    max_gross_exposure: float = 1.0,
    max_instrument_weight: float = 1.0,
    missing_target_policy: Literal["error", "zero"] = "error",
    offset_rule: Literal["net"] = "net",
) -> tuple[dict[str, float], list[dict[str, object]]]:
    """按冻结预算合成目标，并严格执行总敞口和单品种集中度。"""
    del offset_rule
    if not targets:
        raise ValueError("账户级组合没有策略目标")
    unknown = sorted({item.strategy_id for item in targets} - set(strategy_budgets))
    if unknown:
        raise ValueError(f"缺少策略资金预算: {unknown}")
    if any(value < 0 for value in strategy_budgets.values()):
        raise ValueError("策略资金预算不能为负")
    if sum(strategy_budgets.values()) > 1.0 + 1e-12:
        raise ValueError("策略资金预算总和不能超过 1")
    identity = [
        (item.decision_at, item.effective_at, item.strategy_id, item.instrument_id)
        for item in targets
    ]
    if len(identity) != len(set(identity)):
        raise ValueError("StrategyTarget 存在重复身份键")
    decision_times = {item.decision_at for item in targets}
    effective_times = {item.effective_at for item in targets}
    if len(decision_times) != 1 or len(effective_times) != 1:
        raise ValueError("一次账户聚合只能处理同一决策和生效时刻")
    missing = sorted(set(strategy_budgets) - {item.strategy_id for item in targets})
    if missing and missing_target_policy == "error":
        raise ValueError(f"策略缺少目标: {missing}")
    combined: defaultdict[str, float] = defaultdict(float)
    contributions: list[dict[str, object]] = []
    for target in targets:
        contribution = target.target_weight * strategy_budgets[target.strategy_id]
        combined[target.instrument_id] += contribution
        contributions.append(
            {
                "strategy_id": target.strategy_id,
                "instrument_id": target.instrument_id,
                "raw_target_weight": target.target_weight,
                "strategy_budget": strategy_budgets[target.strategy_id],
                "account_contribution": contribution,
                "decision_at": target.decision_at,
                "effective_at": target.effective_at,
                "missing_target_policy": missing_target_policy,
                "offset_rule": "net",
            }
        )
    breaches = {
        instrument_id: weight
        for instrument_id, weight in combined.items()
        if abs(weight) > max_instrument_weight + 1e-12
    }
    if breaches:
        raise ValueError(f"账户目标超过单品种集中度: {breaches}")
    gross = sum(abs(weight) for weight in combined.values())
    if gross > max_gross_exposure + 1e-12:
        raise ValueError(f"账户目标总敞口 {gross:.6f} 超过限制")
    return dict(sorted(combined.items())), contributions
