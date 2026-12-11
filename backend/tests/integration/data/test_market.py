"""验证标准 Bar 的复权口径、血缘字段与 VN.py 往返转换。"""

from __future__ import annotations

import pandas as pd
import pytest

from qrs.data.instruments import standardize_us_equity_daily, us_equity_mapping


def test_split_adjustment_keeps_research_price_continuous() -> None:
    """拆股日前后的标准收盘价应连续，同时保留原始跳变。"""
    raw = pd.DataFrame(
        {
            "date": ["2025-01-02", "2025-01-03"],
            "open": [198.0, 99.0],
            "high": [202.0, 101.0],
            "low": [196.0, 98.0],
            "close": [200.0, 100.0],
            "adjclose": [100.0, 100.0],
            "volume": [1_000.0, 2_000.0],
            "dividends": [0.0, 0.0],
            "split_numerator": [1.0, 2.0],
            "split_denominator": [1.0, 1.0],
        }
    )
    frame = standardize_us_equity_daily(
        raw,
        us_equity_mapping("yahoo_finance", "AAA"),
        "fixture",
        "v1",
    )
    assert frame["close"].tolist() == pytest.approx([100.0, 100.0])
    assert frame["raw_close"].tolist() == pytest.approx([200.0, 100.0])
    assert frame["instrument_id"].unique().tolist() == ["us_equity:AAA"]


def test_standard_bar_roundtrips_through_vnpy() -> None:
    """VN.py 转换应保持执行所需的全部价格和身份字段。"""
    pytest.importorskip("vnpy", reason="往返转换需要可选 VN.py 扩展")
    from qrs.experiment.backtest.engines.vnpy import (
        standard_bar_to_vnpy,
        vnpy_bar_values,
    )

    raw = pd.DataFrame(
        {
            "date": ["2025-01-02"],
            "open": [100.0],
            "high": [102.0],
            "low": [99.0],
            "close": [101.0],
            "adjclose": [101.0],
            "volume": [1_000.0],
            "dividends": [0.0],
            "split_numerator": [1.0],
            "split_denominator": [1.0],
        }
    )
    standard = standardize_us_equity_daily(
        raw,
        us_equity_mapping("yahoo_finance", "AAA"),
        "fixture",
        "v1",
    )
    bar = standard_bar_to_vnpy(standard.iloc[0].to_dict())
    values = vnpy_bar_values(bar)
    assert values["vt_symbol"] == "AAA.SMART"
    assert values["close"] == pytest.approx(101.0)
    assert values["datetime"] == standard.iloc[0]["datetime"]
