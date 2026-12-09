"""在主环境中实现 Qlib 数据导出与 FactorValue 输出归一化。

本模块不导入 Qlib，主运行时可以在没有 Python 3.12 Worker 的情况下正常工作。
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from qrs.factor.definition.base import coerce_factor_frame


def export_qlib_csv(frames: dict[str, pd.DataFrame], destination: Path) -> list[Path]:
    """把标准 Bar 导出为 Qlib dump_bin 工具接受的逐品种 CSV。"""
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise FileExistsError(f"Qlib 导出目录必须为空: {destination}")
    paths: list[Path] = []
    for source_symbol, frame in sorted(frames.items()):
        required = {"date", "open", "high", "low", "close", "volume"}
        missing = sorted(required - set(frame.columns))
        if missing:
            raise ValueError(f"Qlib 导出 {source_symbol} 缺少字段: {missing}")
        exported = frame[["date", "open", "high", "low", "close", "volume"]].copy()
        exported.insert(1, "symbol", source_symbol)
        exported["factor"] = 1.0
        path = destination / f"{source_symbol}.csv"
        exported.to_csv(path, index=False, date_format="%Y-%m-%d")
        paths.append(path)
    if not paths:
        raise ValueError("Qlib 导出没有输入品种")
    return paths


def normalize_qlib_factor_values(
    values: pd.DataFrame,
    factor_id: str,
    instrument_mapping: dict[str, str],
    available_time: time = time(16),
    market_timezone: str = "America/New_York",
) -> pd.DataFrame:
    """把 Qlib MultiIndex 或普通表输出转换为项目 FactorValue 合同。"""
    frame = (
        values.reset_index()
        if isinstance(values.index, pd.MultiIndex)
        else values.copy()
    )
    aliases = {
        "datetime": "date",
        "instrument": "source_symbol",
        "score": "value",
    }
    frame = frame.rename(
        columns={key: value for key, value in aliases.items() if key in frame}
    )
    required = {"date", "source_symbol", "value"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"Qlib Factor 输出缺少字段: {missing}")
    unknown = sorted(set(frame["source_symbol"].astype(str)) - set(instrument_mapping))
    if unknown:
        raise ValueError(f"Qlib Factor 输出含未知品种: {unknown}")
    timezone = ZoneInfo(market_timezone)
    result = pd.DataFrame()
    result["date"] = pd.to_datetime(frame["date"], errors="raise").dt.date
    result["instrument_id"] = frame["source_symbol"].astype(str).map(instrument_mapping)
    result["factor_id"] = factor_id
    result["value"] = pd.to_numeric(frame["value"], errors="raise")
    result["available_at"] = [
        datetime.combine(value, available_time, timezone).astimezone(UTC)
        for value in result["date"]
    ]
    finite = result["value"].dropna().to_numpy(dtype=float)
    if not np.isfinite(finite).all():
        raise ValueError("Qlib Factor 输出包含无穷值")
    if result.duplicated(["date", "instrument_id", "factor_id"]).any():
        raise ValueError("Qlib Factor 输出存在重复键")
    return coerce_factor_frame(result).sort_values(["date", "instrument_id"])
