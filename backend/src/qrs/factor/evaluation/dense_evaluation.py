"""在完整二维网格批量计算逐期统计，保留标签和持仓缺失的原合同。

相关性及平均并列秩按横截面向量化，分组只负责确定真实持仓。
分组标签不完整时收益保持缺失，不使用有标签的子集重算权重。
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd

from qrs.factor.engine.array_statistics import last_axis_quantiles


def _correlation(left, right, valid):
    """逐行计算共同有效观测的 Pearson 相关系数。"""
    count = valid.sum(axis=1, keepdims=True)
    with np.errstate(all="ignore"):
        a = np.where(valid, left, 0).sum(axis=1, keepdims=True) / count
        b = np.where(valid, right, 0).sum(axis=1, keepdims=True) / count
        a = np.where(valid, left - a, 0)
        b = np.where(valid, right - b, 0)
        numerator = (a * b).sum(axis=1)
        denominator = np.sqrt((a * a).sum(axis=1) * (b * b).sum(axis=1))
        return np.clip(numerator / denominator, -1, 1)


def period_statistics(merged, visible, label_valid, horizon, config, output_key):
    """返回现有逐期、分组、费用持仓表和有效统计期数。"""
    label = f"forward_return_{horizon}"
    maturity = f"label_available_at_{horizon}"
    days = sorted(merged.date.unique())
    names = np.array(sorted(merged.instrument_id.unique()))
    grid = pd.MultiIndex.from_product([days, names], names=["date", "instrument_id"])
    aligned = (
        merged.assign(_visible=visible, _label_valid=label_valid)
        .set_index(["date", "instrument_id"])
        .reindex(grid)
    )
    shape = (len(days), len(names))
    values = aligned.value.to_numpy(dtype=float).reshape(shape)
    labels = aligned[label].to_numpy(dtype=float).reshape(shape)
    seen = aligned._visible.fillna(False).to_numpy(dtype=bool).reshape(shape)
    label_ok = aligned._label_valid.fillna(False).to_numpy(dtype=bool).reshape(shape)
    expected = (
        aligned._eligible.fillna(False).to_numpy(dtype=bool).reshape(shape).sum(axis=1)
    )
    denominator = np.where(expected, expected, np.nan)
    eligible = seen & label_ok
    common = eligible.sum(axis=1)
    scores = np.where(eligible, values, np.nan)
    targets = np.where(eligible, labels, np.nan)
    ic = _correlation(values, labels, eligible)
    ranks = pd.DataFrame(scores).rank(axis=1, method="average").to_numpy()
    target_ranks = pd.DataFrame(targets).rank(axis=1, method="average").to_numpy()
    rank_ic = _correlation(ranks, target_ranks, eligible)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        factor_constant = np.nanmax(scores, axis=1) == np.nanmin(scores, axis=1)
        label_constant = np.nanmax(targets, axis=1) == np.nanmin(targets, axis=1)
        edges = last_axis_quantiles(
            np.where(seen, values, np.nan),
            np.linspace(0, 1, config.quantiles + 1),
        )
    reason = np.where(
        common < config.min_assets,
        "sample_insufficient",
        np.where(
            factor_constant,
            "constant_factor",
            np.where(label_constant, "constant_label", "defined"),
        ),
    )
    ic[reason != "defined"] = np.nan
    rank_ic[reason != "defined"] = np.nan
    moments = (
        pd.to_datetime(aligned[maturity], utc=True)
        .astype("datetime64[ns, UTC]")
        .astype("int64")
        .to_numpy()
        .reshape(shape)
    )
    raw_counts, label_counts = seen.sum(axis=1), label_ok.sum(axis=1)
    last_clock = np.where(eligible, moments, np.iinfo(np.int64).min).max(axis=1)
    periods = pd.DataFrame(
        {
            "date": days,
            "output_key": output_key,
            "horizon": horizon,
            "expected_asset_count": expected,
            "raw_valid_count": raw_counts,
            "label_valid_count": label_counts,
            "evaluable_count": common,
            "raw_coverage": raw_counts / denominator,
            "label_coverage": label_counts / denominator,
            "evaluable_coverage": common / denominator,
            "ic": ic,
            "rank_ic": rank_ic,
            "correlation_status": reason,
            "label_mature_at": pd.to_datetime(last_clock, unit="ns", utc=True),
        }
    )
    # 无合格资产时只保留审计网格和质量计数，不能计算比例。
    periods = periods.loc[expected > 0]
    defined_bins = (raw_counts >= config.quantiles) & (np.diff(edges, axis=1) > 0).all(
        axis=1
    )
    assignments = (values[:, :, None] > edges[:, None, 1:-1]).sum(axis=2)
    group_mask = seen[:, :, None] & (
        assignments[:, :, None] == np.arange(config.quantiles)
    )
    counts = group_mask.sum(axis=1)
    finite_counts = (group_mask & label_ok[:, :, None]).sum(axis=1)
    defined_bins &= (counts > 0).all(axis=1) & (raw_counts >= config.min_assets)
    turnover = np.full_like(counts, np.nan, dtype=float)
    # 同一组等权目标的双边换手，重合部分按较小的单标的权重抵消。
    if len(days) > horizon:
        overlap = (group_mask[horizon:] & group_mask[:-horizon]).sum(axis=1)
        denominator = np.maximum(counts[horizon:], counts[:-horizon])
        paired = defined_bins[horizon:] & defined_bins[:-horizon]
        turnover[horizon:][paired] = 2 * (1 - overlap[paired] / denominator[paired])
    sums = np.where(group_mask, labels[:, :, None], 0).sum(axis=1)
    with np.errstate(all="ignore"):
        means = np.where(
            (counts > 0) & (finite_counts == counts), sums / counts, np.nan
        )
    quantiles = pd.DataFrame(
        {
            "date": np.repeat(
                np.array(days, dtype=object)[defined_bins], config.quantiles
            ),
            "output_key": output_key,
            "horizon": horizon,
            "quantile": np.tile(
                np.arange(1, config.quantiles + 1), int(defined_bins.sum())
            ),
            "mean_return": means[defined_bins].ravel(),
            "asset_count": finite_counts[defined_bins].ravel(),
            "holding_count": counts[defined_bins].ravel(),
            "turnover": turnover[defined_bins].ravel(),
        }
    )
    portfolio, top_groups = [], []
    for i, day in enumerate(days):
        port = {
            "date": day,
            "long_members": {},
            "short_members": {},
            "long_return": np.nan,
            "short_return": np.nan,
            "long_short_return": np.nan,
        }
        if defined_bins[i]:
            for side, quantile in (("long", config.quantiles - 1), ("short", 0)):
                count = int(counts[i, quantile])
                port[f"{side}_members"] = {
                    str(name): 1 / count for name in names[group_mask[i, :, quantile]]
                }
                port[f"{side}_return"] = float(means[i, quantile]) * (
                    1 if side == "long" else -1
                )
            port["long_short_return"] = 0.5 * (
                port["long_return"] + port["short_return"]
            )
            top_groups.append(set(port["long_members"]))
        portfolio.append(port)
    result = pd.DataFrame(portfolio)
    result.attrs["undefined_quantile_periods"] = int((~defined_bins).sum())
    return (
        periods.to_dict("records"),
        quantiles.to_dict("records"),
        result,
        top_groups,
        int((reason == "defined").sum()),
    )
