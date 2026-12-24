"""核验跨供应商日期强类型以及 Yahoo 连续期货的可审计结算归一化。"""

import pandas as pd
import pytest

from qrs.data.assets.canonical_schema import (
    coerce_date_column,
    coerce_ohlcv_frame,
    coerce_utc_timestamp,
)
from qrs.data.sources.multi.yahoo.daily import normalize_yahoo_futures_daily


def test_mixed_dates_and_numeric_types_are_canonical():
    """混合日期对象成为字符串，时刻统一 UTC 纳秒，行情固定 float64。"""
    frame = pd.DataFrame(
        {
            "date": ["2026-12-07", pd.Timestamp("2026-12-08")],
            "timestamp": ["2026-12-07T05:00:00Z", "2026-12-08T00:00:00-05:00"],
            "close": ["2", "3"],
            "volume": [1, 2],
        }
    )
    result = coerce_ohlcv_frame(frame)
    assert result.date.tolist() == ["2026-12-07", "2026-12-08"]
    assert str(result.timestamp.dtype) == "datetime64[ns, UTC]"
    assert str(result.close.dtype) == str(result.volume.dtype) == "float64"
    with pytest.raises(ValueError):
        coerce_utc_timestamp(pd.Series(["2026-12-07"]))
    with pytest.raises(ValueError):
        coerce_date_column(pd.Series(["2026-12-07T12:00:00"]))


def test_settlement_overlap_keeps_final_and_reports_removed_record():
    """结算后下一会话心跳被移出，原始时间和删除原因完整可查。"""
    frame = pd.DataFrame(
        {
            "date": ["2026-12-08"] * 2,
            "source_timestamp": pd.to_datetime(
                ["2026-12-08T05:00:00Z", "2026-12-08T23:05:00Z"]
            ),
            "close": [4000.0, 4003.0],
        }
    )
    result = normalize_yahoo_futures_daily(frame, "GC=F", "America/New_York")
    assert result.close.tolist() == [4000.0]
    assert result.attrs["normalization_notes"][0]["removed_record"]["close"] == "4003.0"
    frame.loc[1, "source_timestamp"] = pd.Timestamp("2026-12-08T14:00:00Z")
    with pytest.raises(ValueError, match="已收盘"):
        normalize_yahoo_futures_daily(frame, "GC=F", "America/New_York")


def test_real_chart_parser_retains_normalization_evidence():
    """真实解析入口在检查重复日期前执行结算归一化，审计证据不丢失。"""
    from qrs.data.sources.multi.yahoo.daily import parse_chart_payload

    timestamps = [
        int(pd.Timestamp(value).timestamp())
        for value in ["2026-12-08T05:00:00Z", "2026-12-08T23:05:00Z"]
    ]
    quote = {name: [4.0, 5.0] for name in ["open", "high", "low", "close", "volume"]}
    payload = {
        "chart": {
            "error": None,
            "result": [
                {
                    "timestamp": timestamps,
                    "meta": {"exchangeTimezoneName": "America/New_York"},
                    "indicators": {
                        "quote": [quote],
                        "adjclose": [{"adjclose": [4.0, 5.0]}],
                    },
                }
            ],
        }
    }
    result = parse_chart_payload(payload, "GC=F")
    assert result.close.tolist() == [4.0]
    assert len(result.attrs["normalization_notes"]) == 1
