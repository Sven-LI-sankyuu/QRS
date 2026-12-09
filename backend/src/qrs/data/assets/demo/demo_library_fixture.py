"""扩展完整公式库验收样本，保存可恢复的合成成交依据和10分钟行情。

旧 synthetic-research-v2 生成器保持原样。新版本在空的演示存储中发布，
成交额来自四笔明确价格与数量的合成成交，行业层级分别生成并标记合成来源。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from qrs.data.quality.bar_grid import intraday_bar_ends

from .demo_fixture import SEED, synthetic_tables

VERSION = "synthetic-full-libraries-v1"


def numeric_library_panels(rows=420, assets=16, *, seed=369, group_sizes=(8, 4, 2)):
    """生成可恢复的数值和性能夹具；此面板只用于工程验收，不声明真实市场事实。"""
    if type(rows) is not int or type(assets) is not int or rows < 1 or assets < 2:
        raise ValueError("数值夹具要求正整数行数和至少两个标的")
    generator = np.random.default_rng(seed)
    shape = (rows, assets)
    close = generator.uniform(20, 80, shape)
    opened = close * generator.uniform(0.98, 1.02, shape)
    vwap = (close * 0.7 + opened * 0.3) * generator.uniform(0.995, 1.005, shape)
    volume = generator.uniform(1e4, 1e6, shape)
    values = {
        "close": close,
        "open": opened,
        "high": np.maximum(close, opened) * 1.03,
        "low": np.minimum(close, opened) * 0.97,
        "vwap": vwap,
        "volume": volume,
        "amt": volume * vwap,
        "market_cap": close * 1e8,
    }
    for name, size in zip(
        ("sector", "industry", "subindustry"), group_sizes, strict=True
    ):
        if type(size) is not int or size < 1:
            raise ValueError("合成行业组大小必须为正整数")
        values[name] = np.broadcast_to(np.arange(assets) // size, shape)
    return {
        name: pd.DataFrame(value, columns=[f"S{i:05}" for i in range(assets)])
        for name, value in values.items()
    }


def _trades(frame, generator):
    """以四笔成交的数量和价格计算真实合成成交额及均价。"""
    result = frame.copy()
    weights = generator.dirichlet([3, 1, 1, 3], len(result))
    amount = np.zeros(len(result))
    for number, field in enumerate(("open", "high", "low", "close")):
        result[f"trade_{number}_price"] = result[field]
        result[f"trade_{number}_quantity"] = (
            result.volume.to_numpy() * weights[:, number]
        )
        amount += result[f"trade_{number}_price"] * result[f"trade_{number}_quantity"]
    result["amt"] = amount
    result["vwap"] = result.amt / result.volume.where(result.volume > 0)
    return result


def library_tables():
    """返回日频和日内两条正式标准源、三层行业及同一历史成员版本。"""
    import exchange_calendars as xcals

    tables, members, metadata = synthetic_tables()
    generator = np.random.default_rng(SEED + 1)
    tables["demo.us_equity.1d.raw"] = _trades(
        tables["demo.us_equity.1d.raw"], generator
    )
    industry = tables["demo.us_industry"].copy()
    number = industry.symbol.str.removeprefix("SYN").astype(int)
    changed = number.eq(1) & industry.timestamp.ge(pd.Timestamp("2024-01-01", tz="UTC"))
    for level, size in (("sector", 8), ("industry", 4), ("subindustry", 2)):
        industry[level] = level + "-" + (number // size + changed * 10).astype(str)
    tables["demo.us_industry"] = industry
    calendar = xcals.get_calendar("XNYS", start="2025-08-20", end="2025-10-10")
    sessions = calendar.sessions_in_range("2025-09-02", "2025-09-30")
    ends = intraday_bar_ends(calendar, sessions)
    pieces = []
    for index, symbol in enumerate(metadata["symbols"][:-1]):
        close = (30 + index * 8) * np.exp(
            np.cumsum(generator.normal(0, 0.003, len(ends)))
        )
        opened = close * np.exp(generator.normal(0, 0.001, len(ends)))
        frame = pd.DataFrame(
            {
                "symbol": symbol,
                "timestamp": ends - pd.Timedelta(minutes=10),
                "bar_end": ends,
                "available_at": ends,
                "open": opened,
                "close": close,
                "adjclose": close,
                "high": np.maximum(opened, close) * 1.003,
                "low": np.minimum(opened, close) * 0.997,
                "volume": generator.integers(100, 100000, len(ends)).astype(float),
            }
        )
        if index == 2:
            frame.loc[30, "volume"] = 0
        frame = _trades(frame, generator)
        if index == 3:
            frame = frame.drop(index=[100])
        if index == 4:
            frame.loc[200, "available_at"] += pd.Timedelta(minutes=11)
        pieces.append(frame)
    tables["demo.us_equity.10m.raw"] = pd.concat(pieces, ignore_index=True)
    metadata.update(
        version=VERSION,
        intraday_start="2025-09-02",
        intraday_end_exclusive="2025-10-01",
        trade_basis=(
            "four_saved_trades; amt=sum(price*quantity); vwap=amt/volume; currency=USD"
        ),
        industry_basis="independently_generated_synthetic_sector_industry_subindustry",
    )
    return tables, members, metadata
