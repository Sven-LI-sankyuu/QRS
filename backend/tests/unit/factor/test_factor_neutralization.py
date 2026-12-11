"""核对逐日残差正交、成员掩码和暴露未来变异不变性。"""

from datetime import time

import numpy as np
import pandas as pd
import pytest

from qrs.factor.definition.base import FactorContext, build_factor_frame
from qrs.factor.engine.processing import (
    FactorProcessingConfig,
    process_factor_values,
)


def test_pit_residual_is_orthogonal_and_ignores_future_exposures():
    """逐日残差与截距、行业、市值和Beta的内积均接近机器精度。"""
    rng = np.random.default_rng(9)
    dates = pd.date_range("2025-01-01", periods=3)
    symbols = [f"S{i}" for i in range(16)]
    index = pd.MultiIndex.from_product([dates, symbols], names=["date", "symbol"])
    exposures = pd.DataFrame(
        {
            "industry": [i % 3 for _ in dates for i in range(16)],
            "log_market_cap": rng.normal(size=48),
            "beta": rng.normal(size=48),
        },
        index=index,
    )
    values = build_factor_frame(
        "price_momentum",
        {
            symbol: pd.DataFrame({"date": dates, "value": rng.normal(size=3)})
            for symbol in symbols
        },
        FactorContext("America/New_York", time(16)),
    )
    mask = pd.DataFrame(True, index=dates, columns=symbols)
    mask.loc[:, "S15"] = False
    config = FactorProcessingConfig(
        neutralize_industry=True, neutralize_size=True, neutralize_beta=True
    )
    result = process_factor_values(
        values, config, exposures=exposures, universe_mask=mask
    )
    assert result.loc[result.instrument_id.eq("S15"), "value"].isna().all()
    for day, group in result.loc[result.value.notna()].groupby("date"):
        exposure = exposures.loc[pd.Timestamp(day)].loc[group.instrument_id]
        design = np.column_stack(
            [
                np.ones(len(group)),
                pd.get_dummies(exposure.industry, drop_first=True, dtype=float),
                exposure[["log_market_cap", "beta"]],
            ]
        )
        assert np.max(np.abs(design.T @ group.value.to_numpy())) < 1e-9
    changed = exposures.copy()
    changed.loc[(dates[-1], slice(None)), "log_market_cap"] = 1000
    changed.loc[(dates[-1], slice(None)), "industry"] = 99
    after = process_factor_values(values, config, exposures=changed, universe_mask=mask)
    pd.testing.assert_frame_equal(
        result.loc[result.date.lt(dates[-1].date())],
        after.loc[after.date.lt(dates[-1].date())],
    )
    with pytest.raises(ValueError, match="暴露"):
        process_factor_values(values, config)
    insufficient = process_factor_values(
        values.loc[values.instrument_id.isin(symbols[:4])], config, exposures=exposures
    )
    assert insufficient.value.isna().all()
    assert set(insufficient.neutralization_status) == {"sample_insufficient"}
