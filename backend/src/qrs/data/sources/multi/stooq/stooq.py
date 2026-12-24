"""读取 Stooq 官方 CSV 日线，整段返回并保留来源边界，供显式声明的展示备用路由使用。"""

from __future__ import annotations

import io
import re
from datetime import date
from pathlib import Path

import pandas as pd

from qrs.config import Settings
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import sha256_file, write_json


def fetch_daily(
    settings: Settings, symbol: str, start: date, end: date, evidence: Path
) -> pd.DataFrame:
    """仅接受显式美股或 ETF 代码；验证码、空文件与不支持的市场明确失败。"""
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", symbol):
        raise ValueError("Stooq 备用路由仅支持明确的美国证券代码")
    code = symbol.lower() + ".us"
    with build_http_session("stooq", settings) as session:
        response = session.get(
            "https://stooq.com/q/d/l/",
            params={
                "s": code,
                "i": "d",
                "d1": start.strftime("%Y%m%d"),
                "d2": (pd.Timestamp(end) - pd.Timedelta(days=1)).strftime("%Y%m%d"),
            },
        )
        response.raise_for_status()
        raw = response.content
    evidence.mkdir(parents=True, exist_ok=True)
    path = evidence / f"{code}.csv"
    path.write_bytes(raw)
    frame = pd.read_csv(io.BytesIO(raw)).rename(columns=str.lower)
    if frame.empty or not {"date", "open", "high", "low", "close", "volume"} <= set(
        frame
    ):
        raise ValueError("Stooq 未返回完整 CSV 日线，原文已保留")
    frame["date"] = pd.to_datetime(frame.date)
    frame["symbol"] = symbol
    frame["adjclose"] = frame.close
    frame["dividends"] = 0.0
    frame["split_numerator"] = frame["split_denominator"] = 1.0
    frame.attrs["provider_used"] = "stooq"
    write_json(
        path.with_suffix(".source.json"),
        {
            "provider": "stooq",
            "upstream_symbol": code,
            "url": "https://stooq.com/q/d/l/",
            "sha256": sha256_file(path),
            "adjustment": "source_close_no_total_return_claim",
        },
    )
    return frame
