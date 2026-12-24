"""显式来源切换时发布完整新版本，保留逐证券原始响应及来源口径。

Yahoo 沿用既有适配器；A 股替代源整段重建，不拼接旧来源价格。
新候选先验证证券身份、完整日历、复权字段和目标日，再登记只增不改的版本。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from qrs.data.sources.multi.eastmoney import kline_rows, request_klines


class SourceResponseError(RuntimeError):
    """携带来源 HTTP 状态及原始证据，便于统一错误分类。"""


def eastmoney_frame(
    session: requests.Session,
    definition: Any,
    start: date,
    end: date,
    evidence: Path,
) -> pd.DataFrame:
    """核对 A 股证券身份，分别保存原始行情和基金前复权收盘字段。"""
    symbol = definition.upstream_symbol
    suffix = symbol.rsplit(".", 1)[-1]
    if suffix not in {"SS", "SZ"}:
        raise ValueError(f"东方财富适配尚未支持该证券市场：{symbol}")
    code = symbol.split(".", 1)[0]
    market = 1 if suffix == "SS" else 0
    frames = []
    adjustments = (0, 1) if definition.relationship == "investable_proxy" else (0,)
    for adjustment in adjustments:
        secid = f"{market}.{code}"
        response = request_klines(session, secid, 101, adjustment, start, end)
        (evidence / f"{definition.benchmark_id}-{adjustment}.response").write_bytes(
            response.content
        )
        if response.status_code != 200:
            raise SourceResponseError(f"东方财富 HTTP {response.status_code}")
        values = kline_rows(response.json(), secid)
        if not values or any(len(row) != 11 for row in values):
            raise ValueError(f"东方财富日线字段缺失：{symbol}")
        frame = pd.DataFrame(
            values,
            columns=[
                "date",
                "open",
                "close",
                "high",
                "low",
                "volume",
                "amount",
                "amplitude",
                "return",
                "change",
                "turnover",
            ],
        )
        frame["date"] = pd.to_datetime(frame["date"])
        frame = frame.loc[
            (frame.date.dt.date >= start) & (frame.date.dt.date < end)
        ].copy()
        for field in ("open", "close", "high", "low", "volume"):
            frame[field] = pd.to_numeric(frame[field], errors="raise")
        if frame.empty or frame.date.duplicated().any():
            raise ValueError(f"东方财富请求范围为空或有重复交易日：{symbol}")
        frames.append(frame.set_index("date"))
    raw = frames[0]
    adjusted = frames[-1]
    if not raw.index.equals(adjusted.index):
        raise ValueError(f"东方财富原始价格与复权价格日期不一致：{symbol}")
    result = raw[["open", "high", "low", "close", "volume"]].copy()
    result["adjclose"] = adjusted["close"]
    result["symbol"] = definition.benchmark_id
    return result.reset_index()[
        ["symbol", "date", "open", "high", "low", "close", "adjclose", "volume"]
    ]
