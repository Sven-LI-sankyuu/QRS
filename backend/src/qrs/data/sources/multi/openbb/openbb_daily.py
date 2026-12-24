"""把 OpenBB 双口径日线桥接到现有标准行情与研究读取合同。

来源快照保留下载时刻；研究入口单独审计完整交易日历与复权关系，并要求实验
显式接受收盘可用假设。转换复用现有日线标准化，不额外建立一份数据事实。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal

import numpy as np
import pandas as pd

from qrs.data.instruments import standardize_us_equity_daily, us_equity_mapping
from qrs.data.quality.audit import expected_sessions


def normalize_daily_pair(payload: dict[str, Any], symbol: str) -> pd.DataFrame:
    """核对两份日线，保留拆股口径 OHLC 与分红复权收盘。"""
    raw = pd.DataFrame(payload["records"])
    adjusted = pd.DataFrame(payload["adjusted_records"])
    required = ["date", "open", "high", "low", "close", "volume"]
    for frame in (raw, adjusted):
        if frame.empty or not set(required).issubset(frame.columns):
            raise ValueError("OpenBB 日线为空或缺少 OHLCV 字段")
        if "symbol" in frame and not frame["symbol"].eq(symbol).all():
            raise ValueError("OpenBB 返回的 symbol 与请求不一致")
        frame["date"] = pd.to_datetime(frame["date"], errors="raise").dt.date
        if frame["date"].duplicated().any():
            raise ValueError("OpenBB 日线日期重复")
        frame.sort_values("date", inplace=True, ignore_index=True)
        values = frame[required[1:]].to_numpy(dtype=float)
        if (
            not np.isfinite(values).all()
            or (values[:, :4] <= 0).any()
            or (values[:, 4] < 0).any()
        ):
            raise ValueError("OpenBB 日线存在非有限数值或非法价格、成交量")
    if not raw["date"].equals(adjusted["date"]):
        raise ValueError("OpenBB 两种口径日期不一致，拒绝补齐或丢弃行")
    if not raw["volume"].equals(adjusted["volume"]):
        raise ValueError("OpenBB 两种口径成交量不一致")
    factor = adjusted["close"] / raw["close"]
    for field in ("open", "high", "low", "close"):
        if not np.allclose(raw[field] * factor, adjusted[field], rtol=1e-8, atol=1e-8):
            raise ValueError("OpenBB 双口径 OHLC 无法由同一复权因子解释")
    for field in ("dividend", "split_ratio"):
        for frame in (raw, adjusted):
            frame[field] = pd.to_numeric(frame[field], errors="raise").fillna(0)
        if not raw[field].equals(adjusted[field]):
            raise ValueError("OpenBB 两次获取的公司行动不一致")
        if not np.isfinite(raw[field]).all() or (raw[field] < 0).any():
            raise ValueError("OpenBB 公司行动数值非法")
    result = raw[required].copy()
    result.insert(0, "symbol", symbol)
    result["adjclose"] = adjusted["close"]
    result["dividends"] = raw["dividend"]
    result["split_numerator"] = raw["split_ratio"]
    result["split_denominator"] = np.where(raw["split_ratio"] > 0, 1.0, 0.0)
    return result


def research_frame(
    frame: pd.DataFrame, symbol: str, dataset_id: str, revision: str
) -> pd.DataFrame:
    """保留获取时刻血缘，历史可用时刻由实验的收盘假设显式生成。"""
    bars = standardize_us_equity_daily(
        frame.drop(columns=["available_at"], errors="raise"),
        us_equity_mapping("openbb_yfinance", symbol),
        dataset_id,
        revision,
    )
    bars["retrieved_at"] = frame.sort_values("date")["retrieved_at"].to_numpy()
    return bars


def audit_daily_coverage(
    frame: pd.DataFrame,
    subject: str,
    start: str,
    end: str,
    dataset_id: str,
    revision: str,
    coverage_policy: Literal["full_request", "per_symbol"] = "full_request",
) -> dict[str, Any]:
    """核验完整请求或每股实际首末区间，保留首尾缺口供研究引用约束。"""
    if frame.empty:
        raise ValueError(f"{subject} 没有可用于研究的日线")
    observed = {str(day) for day in frame["date"]}
    expected = expected_sessions(start, end)
    first, last = min(observed), max(observed)
    required = expected
    if coverage_policy == "per_symbol":
        required = {day for day in expected if first <= day <= last}
    if observed != required:
        raise ValueError(
            f"{subject} 交易日覆盖不完整: 缺少 {len(required - observed)}，"
            f"多出 {len(observed - required)}"
        )
    research_frame(frame, subject, dataset_id, revision)
    return {
        "symbol": subject,
        "first_date": first,
        "last_date": last,
        "end_exclusive": str(pd.Timestamp(last).date() + timedelta(days=1)),
        "rows": len(frame),
        "leading_missing_sessions": len([day for day in expected if day < first]),
        "trailing_missing_sessions": len([day for day in expected if day > last]),
        "coverage_policy": coverage_policy,
    }
