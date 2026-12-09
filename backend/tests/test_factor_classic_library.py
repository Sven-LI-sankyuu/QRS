"""验收经典目录完整性、已有公式复用、财务比率与拆股口径。"""

from datetime import time

import numpy as np
import pandas as pd
import pytest
from _data_infra_fixtures import demo_settings as demo_settings
from _data_infra_fixtures import make_panel

from qrs.experiment.research.pit_research import panel_frames
from qrs.factor.definition.base import FactorContext
from qrs.factor.definition.registry import compute_factor, factor_warmup, get_factor
from qrs.factor.library.classic.fundamentals import CLASSIC_FACTORS


def test_catalogue_contracts_and_hand_calculated_fundamentals():
    """20项定义均可登记；净资产收益率与资产同比采用明确分母。"""
    assert len(CLASSIC_FACTORS) == 20
    context = FactorContext("America/New_York", time(16))
    frame = pd.DataFrame(
        {
            "date": pd.bdate_range("2025-01-01", periods=3),
            "close": [100.0, 110.0, 121.0],
            "net_income": [10.0, 12.0, 14.0],
            "equity": [100.0, 100.0, 100.0],
            "assets": [200.0, 220.0, 240.0],
            "assets_prior_year": [100.0, 110.0, 120.0],
        }
    )
    roe = compute_factor("classic_roe", {"A": frame}, context)
    np.testing.assert_allclose(roe.value, [0.10, 0.12, 0.14])
    growth = compute_factor("classic_asset_growth", {"A": frame}, context)
    np.testing.assert_allclose(growth.value, [1.0, 1.0, 1.0])
    assert factor_warmup("classic_mom_12_1") == 252
    for key in CLASSIC_FACTORS:
        definition = get_factor(key).definition
        assert definition.primary_kind.value == "state"
        assert definition.description and definition.formula and definition.time_rule
    with pytest.raises(ValueError, match="market_cap"):
        compute_factor("classic_bm_proxy", {"A": frame}, context)


def test_demo_split_and_fiscal_growth_are_consistent(demo_settings):
    """拆股日原始价格减半、股数翻倍，复权收益与市值连续且同比来自财政期。"""
    panel = make_panel(demo_settings)
    frames = panel_frames(panel, require_asset_growth=True)
    _, metadata = demo_settings
    split_day = pd.Timestamp(metadata["split_at"]).date()
    frame = frames["SYN00"]
    at = frame.index[frame.date.eq(str(split_day))][0]
    assert frame.shares.iloc[at] == 2 * frame.shares.iloc[at - 1]
    raw = frame.raw_close.iloc[at] / frame.raw_close.iloc[at - 1]
    adjusted = frame.close.iloc[at] / frame.close.iloc[at - 1]
    assert adjusted == pytest.approx(raw * 2)
    assert frame.market_cap.iloc[at] / frame.market_cap.iloc[at - 1] == pytest.approx(
        adjusted
    )
    assert frame.assets_prior_year.notna().any()
    growth = compute_factor(
        "classic_asset_growth",
        {"SYN00": frame},
        FactorContext("America/New_York", time(16)),
    )
    assert growth.value.dropna().between(0.025, 0.03).all()
