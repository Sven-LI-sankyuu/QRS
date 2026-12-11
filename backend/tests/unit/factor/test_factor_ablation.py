"""独立核对FDR阶梯校正与冗余、独立候选的共同样本消融。"""

import numpy as np
import pandas as pd
import pytest

from qrs.factor.evaluation.ablation import (
    benjamini_hochberg_fdr,
    incremental_ablation,
)


def test_bh_matches_manual_monotone_adjustment():
    """按排序p乘假设数再做后向累计最小值核对。"""
    values = {"a": 0.01, "b": 0.04, "c": 0.03, "d": 0.2}
    assert benjamini_hochberg_fdr(values) == pytest.approx(
        {"a": 0.04, "b": 0.0533333333333, "c": 0.0533333333333, "d": 0.2}
    )
    with pytest.raises(ValueError):
        benjamini_hochberg_fdr({"bad": np.nan})


def test_redundancy_and_independent_signal_are_distinguished():
    """重复候选没有正交预测力；独立标签驱动候选保留显著增量。"""
    rng = np.random.default_rng(5)
    dates = pd.date_range("2025-01-01", periods=80)
    base = pd.DataFrame(rng.normal(size=(80, 20)), index=dates)
    novel = pd.DataFrame(rng.normal(size=(80, 20)), index=dates)
    labels = novel * 0.02 + pd.DataFrame(rng.normal(0, 0.01, (80, 20)), index=dates)
    result = incremental_ablation(
        {"base": base, "duplicate": base * 2, "novel": novel}, ["base"], labels
    )
    duplicate = result["candidates"]["duplicate"]
    independent = result["candidates"]["novel"]
    assert duplicate["orthogonal_mean_ic"] is None
    assert duplicate["orthogonal_period_count"] == 0
    assert independent["orthogonal_mean_ic"] > 0.75
    assert independent["orthogonal_nw_tstat"] > 10
    assert independent["common_period_count"] == 80
    assert independent["ic_ir_delta"] > 1
