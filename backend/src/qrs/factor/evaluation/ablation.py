"""批量因子控制多重检验，并在共同样本上核验候选相对基线的增量。

正交化只消费当日因子，组合等权之前按截面标准化；统计推断使用完整
日期距离和已成熟标签，净夏普增量沿用统一费用诊断合同。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from qrs.factor.evaluation.statistics import FactorEvaluationConfig, evaluate_factor

from .diagnostics import (
    cost_diagnostics,
    information_ratio,
    newey_west_tstat,
    quantile_portfolio,
)


def benjamini_hochberg_fdr(pvalues: dict[str, float]) -> dict[str, float]:
    """对完整假设族执行BH阶梯校正，保序返回有限q值。"""
    if any(not np.isfinite(value) or not 0 <= value <= 1 for value in pvalues.values()):
        raise ValueError("FDR输入p值必须为0到1之间的有限数值")
    ordered = sorted(pvalues, key=lambda key: pvalues[key])
    minimum = 1.0
    corrected = {}
    for rank in range(len(ordered), 0, -1):
        key = ordered[rank - 1]
        minimum = min(minimum, pvalues[key] * len(ordered) / rank)
        corrected[key] = float(minimum)
    return {key: corrected[key] for key in pvalues}


def screen_factor_batch(
    candidate_frames: dict[str, pd.DataFrame],
    frames: dict[str, pd.DataFrame],
    config: FactorEvaluationConfig | None = None,
    *,
    delisting_returns: pd.DataFrame | None = None,
) -> dict:
    """评价所有候选与持有期，并对整个因子乘持有期假设族校正排序IC。"""
    if not candidate_frames:
        raise ValueError("候选因子集合为空")
    parsed = config or FactorEvaluationConfig()
    results, rows, tests = {}, [], {}
    undefined = set()
    for key, values in candidate_frames.items():
        result = evaluate_factor(
            values, frames, parsed, delisting_returns=delisting_returns
        )
        results[key] = result.metrics
        for horizon in parsed.horizons:
            metrics = result.metrics["horizons"][str(horizon)]
            identity = f"{key}:{horizon}"
            pvalue = metrics["rank_ic_nw_pvalue"]
            tests[identity] = pvalue if pvalue is not None else 1.0
            if pvalue is None:
                undefined.add(identity)
            rows.append(
                {
                    "factor_key": key,
                    "horizon": horizon,
                    "pvalue": pvalue,
                    "period_count": metrics["period_count"],
                    "evaluable_count": metrics["evaluable_count"],
                    "expected_grid_count": metrics["expected_grid_count"],
                }
            )
    corrected = benjamini_hochberg_fdr(tests)
    for row in rows:
        identity = f"{row['factor_key']}:{row['horizon']}"
        row["qvalue"] = None if identity in undefined else corrected[identity]
    return {
        "factors": results,
        "screening": rows,
        "audit": {
            "candidate_count": len(candidate_frames),
            "hypothesis_count": len(tests),
            "defined_test_count": len(tests) - len(undefined),
            "test": "two_sided_rank_ic_Newey_West",
            "fdr_family": "all_candidates_and_horizons; undefined_reserved_at_p1",
            "fdr_assumption": (
                "independent_or_positive_dependence; "
                "correlated_candidates_not_a_guarantee"
            ),
        },
    }


def _score_panel(frame: pd.DataFrame) -> pd.DataFrame:
    """从标准因子长表或显式二维信号表取得有效信号。"""
    if {"date", "instrument_id", "value"}.issubset(frame):
        selected = frame.copy()
        if "status" in selected:
            selected.loc[
                ~selected.status.isin(["valid", "confirmed_no_event"]), "value"
            ] = np.nan
        if {"available_at", "decision_at"}.issubset(selected):
            selected.loc[
                pd.to_datetime(selected.available_at, utc=True).gt(
                    pd.to_datetime(selected.decision_at, utc=True)
                ),
                "value",
            ] = np.nan
        return selected.pivot(
            index="date", columns="instrument_id", values="value"
        ).sort_index()
    if (
        not frame.index.is_unique
        or not frame.index.is_monotonic_increasing
        or not frame.columns.is_unique
    ):
        raise ValueError("消融面板日期与标的必须唯一且日期递增")
    return frame.astype(float)


def _cross_sectional_ic(scores, labels, min_assets):
    """逐日计算完整共同样本的线性信息系数。"""
    counts = (scores.notna() & labels.notna()).sum(axis=1)
    correlations = scores.corrwith(labels, axis=1).where(counts >= min_assets)
    return correlations


def incremental_ablation(
    candidate_frames: dict[str, pd.DataFrame],
    baseline_keys: list[str],
    forward_returns: pd.DataFrame,
    *,
    horizon: int = 1,
    cost_bps: float = 10,
    quantiles: int = 5,
    min_assets: int = 8,
    periods_per_year: float = 252,
) -> dict:
    """候选逐日投影到基线补空间，并在同一可见信号网格比较等权组合。"""
    if (
        not baseline_keys
        or len(set(baseline_keys)) != len(baseline_keys)
        or set(baseline_keys) - set(candidate_frames)
    ):
        raise ValueError("消融基线必须非空、唯一且存在于候选集合")
    if (
        type(horizon) is not int
        or horizon < 1
        or not np.isfinite(cost_bps)
        or cost_bps < 0
    ):
        raise ValueError("消融持有期或成本非法")
    panels = {
        key: _score_panel(frame).reindex(
            index=forward_returns.index, columns=forward_returns.columns
        )
        for key, frame in candidate_frames.items()
    }
    output = {}
    for key in [key for key in panels if key not in baseline_keys]:
        residual = pd.DataFrame(
            np.nan, index=forward_returns.index, columns=forward_returns.columns
        )
        baseline = residual.copy()
        augmented = residual.copy()
        audit = []
        for day in forward_returns.index:
            scores = pd.DataFrame(
                {name: panels[name].loc[day] for name in [*baseline_keys, key]}
            ).dropna()
            scales = scores.std(ddof=0)
            if len(scores) < min_assets or (scales <= 1e-14).any():
                audit.append(
                    {
                        "date": str(day),
                        "status": "insufficient_or_constant_signal",
                        "count": len(scores),
                    }
                )
                continue
            standardized = (scores - scores.mean()) / scales
            design = np.column_stack(
                [np.ones(len(scores)), standardized[baseline_keys]]
            )
            if len(scores) <= np.linalg.matrix_rank(design):
                audit.append(
                    {
                        "date": str(day),
                        "status": "no_residual_degrees_of_freedom",
                        "count": len(scores),
                    }
                )
                continue
            target = standardized[key].to_numpy()
            orthogonal = (
                target - design @ np.linalg.lstsq(design, target, rcond=None)[0]
            )
            if np.std(orthogonal) > 1e-12:
                residual.loc[day, scores.index] = orthogonal
            baseline.loc[day, scores.index] = standardized[baseline_keys].mean(axis=1)
            augmented.loc[day, scores.index] = standardized.mean(axis=1)
            audit.append(
                {
                    "date": str(day),
                    "status": "defined"
                    if np.std(orthogonal) > 1e-12
                    else "redundant_candidate",
                    "count": len(scores),
                }
            )
        orthogonal_ic = _cross_sectional_ic(residual, forward_returns, min_assets)
        base_ic = _cross_sectional_ic(baseline, forward_returns, min_assets)
        augmented_ic = _cross_sectional_ic(augmented, forward_returns, min_assets)
        common = base_ic.notna() & augmented_ic.notna()
        base_ir, aug_ir = (
            information_ratio(base_ic.where(common)),
            information_ratio(augmented_ic.where(common)),
        )
        base_port = quantile_portfolio(baseline, forward_returns, quantiles)
        aug_port = quantile_portfolio(augmented, forward_returns, quantiles)
        usable = (
            base_port.long_short_return.notna() & aug_port.long_short_return.notna()
        )
        for portfolio in (base_port, aug_port):
            portfolio.loc[~usable, "long_short_return"] = np.nan
        base_cost = cost_diagnostics(
            base_port, horizon, (float(cost_bps),), periods_per_year=periods_per_year
        )
        aug_cost = cost_diagnostics(
            aug_port, horizon, (float(cost_bps),), periods_per_year=periods_per_year
        )
        base_sharpe = (
            base_cost["cost_scenarios"][0]["net_sharpe"]
            if base_cost["cost_scenarios"]
            else None
        )
        aug_sharpe = (
            aug_cost["cost_scenarios"][0]["net_sharpe"]
            if aug_cost["cost_scenarios"]
            else None
        )
        tstat, pvalue = newey_west_tstat(orthogonal_ic, max(horizon - 1, 1))
        output[key] = {
            "orthogonal_mean_ic": float(orthogonal_ic.mean())
            if orthogonal_ic.notna().any()
            else None,
            "orthogonal_nw_tstat": tstat,
            "orthogonal_nw_pvalue": pvalue,
            "orthogonal_period_count": int(orthogonal_ic.notna().sum()),
            "common_period_count": int(common.sum()),
            "baseline_mean_ic": float(base_ic[common].mean()) if common.any() else None,
            "augmented_mean_ic": float(augmented_ic[common].mean())
            if common.any()
            else None,
            "mean_ic_delta": float((augmented_ic[common] - base_ic[common]).mean())
            if common.any()
            else None,
            "baseline_ic_ir": base_ir,
            "augmented_ic_ir": aug_ir,
            "ic_ir_delta": aug_ir - base_ir
            if base_ir is not None and aug_ir is not None
            else None,
            "baseline_net_sharpe": base_sharpe,
            "augmented_net_sharpe": aug_sharpe,
            "net_sharpe_delta": aug_sharpe - base_sharpe
            if base_sharpe is not None and aug_sharpe is not None
            else None,
            "sample_audit": audit,
            "cost_bps": cost_bps,
        }
    if not output:
        raise ValueError("消融至少需要一个基线以外的候选")
    return {
        "baseline_keys": baseline_keys,
        "horizon": horizon,
        "candidates": output,
        "convention": (
            "same_day_OLS; equal_weight_cross_sectional_zscores; "
            "fixed_common_signal_grid; no_fitted_future_weights"
        ),
    }
