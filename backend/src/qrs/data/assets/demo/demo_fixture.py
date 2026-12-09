"""生成固定种子的离线研究样本，通过正式合并与合同审计发布。

所有公司与行情均为合成数据，包含真实结构的拆股、退市损失、披露延迟和
行业变更。文件与标的池内容寻址，重复 seed 不改写既有外部事实。
"""

from __future__ import annotations

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from qrs.config import Settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.universe.pit import build_pit_universe_from_table
from qrs.io import read_json, write_json

DEMO_VERSION = "synthetic-research-v2"
SEED = 20261209


def synthetic_tables() -> tuple[dict[str, pd.DataFrame], pd.DataFrame, dict]:
    """固定数据覆盖 2023 至 2025 年，生成与墙钟和机器环境无关的表。"""
    generator = np.random.default_rng(SEED)
    calendar = xcals.get_calendar("XNYS", start="2022-12-20", end="2026-01-10")
    dates = calendar.sessions_in_range("2023-01-01", "2025-12-31")
    days = [day.date().isoformat() for day in dates]
    opened = [day.tz_localize("America/New_York").tz_convert("UTC") for day in dates]
    available = [calendar.session_close(day) for day in dates]
    split_at = days[len(days) // 3]
    delisted_at = days[len(days) // 2]
    prices = []
    members = []
    facts = []
    industries = []
    symbols = [f"SYN{index:02}" for index in range(16)]
    for index, symbol in enumerate(symbols):
        latent = (30 + index * 8) * np.exp(
            np.cumsum(generator.normal(0.0003, 0.014, len(days)))
        )
        daily_open = latent * np.exp(generator.normal(0, 0.003, len(days)))
        high = np.maximum(latent, daily_open) * (
            1 + generator.uniform(0.001, 0.015, len(days))
        )
        low = np.minimum(latent, daily_open) * (
            1 - generator.uniform(0.001, 0.015, len(days))
        )
        split = np.array([2 if index == 0 and day >= split_at else 1 for day in days])
        frame = pd.DataFrame(
            {
                "symbol": symbol,
                "date": days,
                "timestamp": opened,
                "available_at": available,
                "open": daily_open / split,
                "high": high / split,
                "low": low / split,
                "close": latent / split,
                "adjclose": latent / 2 if index == 0 else latent,
                "volume": generator.integers(100000, 5000000, len(days)).astype(float)
                * split,
                "dividends": 0.0,
                "split_numerator": [
                    2.0 if index == 0 and day == split_at else 1.0 for day in days
                ],
                "split_denominator": 1.0,
            }
        )
        if index == 15:
            frame = frame.loc[frame.date.lt(delisted_at)]
        prices.append(frame)
        members.append(
            {
                "symbol": symbol,
                "entity_id": f"synthetic-company-{index:02}",
                "effective_from": days[0],
                "effective_to": delisted_at if index == 15 else None,
                "status": "delisted" if index == 15 else "active",
                "delisted_at": delisted_at if index == 15 else None,
                "delisting_return": -0.35 if index == 15 else None,
                "source_revision": DEMO_VERSION,
            }
        )
        for quarter, period in enumerate(pd.period_range("2022Q4", "2025Q3", freq="Q")):
            end = period.end_time.normalize()
            start = period.start_time.normalize()
            lag = 30 + (quarter + index) % 16
            reported = (end + pd.Timedelta(days=lag)).tz_localize(
                "America/New_York"
            ) + pd.Timedelta(hours=10)
            if reported.date().isoformat() > days[-1] or (
                index == 15 and reported.date().isoformat() >= delisted_at
            ):
                continue
            cik = f"{index + 1:010}"
            for metric, value in [
                ("revenue", (index + 1) * 1e7 * (1 + 0.02 * quarter)),
                (
                    "net_income",
                    (index + 1)
                    * 1e6
                    * (1 + 0.01 * quarter)
                    * (0.7 + index * 0.04 + 0.08 * np.sin(quarter + index)),
                ),
                ("assets", (index + 1) * 5e7 * (1 + (0.007 + index * 0.001) * quarter)),
                ("equity", (index + 1) * 2e7 * (1 + 0.01 * quarter)),
            ]:
                facts.append(
                    {
                        "symbol": symbol,
                        "timestamp": reported.tz_convert("UTC"),
                        "available_at": reported.tz_convert("UTC"),
                        "reported_at": reported.tz_convert("UTC"),
                        "cik": cik,
                        "metric": metric,
                        "concept": metric,
                        "period_start": start.date().isoformat(),
                        "period_end": end.date().isoformat(),
                        "unit": "USD",
                        "value": float(value),
                        "status": "valid",
                        "accession_number": f"{cik}-{quarter:02}",
                        "record_id": f"{quarter}-{metric}",
                    }
                )
        # 股数以公司行动后的实际股数记录，拆股日即可知，独立于季度披露。
        for share_day, share_count in [
            (days[0], 1e7 * (1 + index * 0.1)),
            *([(split_at, 2e7)] if index == 0 else []),
        ]:
            at = calendar.session_close(pd.Timestamp(share_day))
            facts.append(
                {
                    "symbol": symbol,
                    "timestamp": at,
                    "available_at": at,
                    "reported_at": at,
                    "cik": cik,
                    "metric": "shares",
                    "concept": "shares",
                    "period_start": share_day,
                    "period_end": share_day,
                    "unit": "shares",
                    "value": share_count,
                    "status": "valid",
                    "accession_number": f"{cik}-shares-{share_day}",
                    "record_id": f"shares-{share_day}",
                }
            )
        for year in range(2023, 2026):
            at = pd.Timestamp(f"{year}-01-01", tz="UTC")
            if index == 15 and at.date().isoformat() >= delisted_at:
                continue
            industries.append(
                {
                    "symbol": symbol,
                    "timestamp": at,
                    "available_at": at,
                    "cik": f"{index + 1:010}",
                    "sic": str(
                        2000
                        + index // 4 * 100
                        + (1000 if index == 1 and year >= 2024 else 0)
                    ),
                    "status": "valid",
                    "record_id": str(year),
                    "accession_number": f"industry-{index}-{year}",
                }
            )
    benchmark = pd.concat(prices).groupby("date").close.mean().reindex(days).to_numpy()
    bench = pd.DataFrame(
        {
            "symbol": "SYNBENCH",
            "date": days,
            "timestamp": opened,
            "available_at": available,
            "open": benchmark,
            "high": benchmark * 1.005,
            "low": benchmark * 0.995,
            "close": benchmark,
            "adjclose": benchmark,
            "volume": 1e7,
        }
    )
    metadata = {
        "version": DEMO_VERSION,
        "seed": SEED,
        "start": days[0],
        "end_exclusive": "2026-01-01",
        "symbols": symbols,
        "split_symbol": symbols[0],
        "split_at": split_at,
        "delisted_symbol": symbols[-1],
        "delisted_at": delisted_at,
        "delisting_return": -0.35,
        "synthetic": True,
    }
    return (
        {
            "demo.us_equity.1d.raw": pd.concat(prices, ignore_index=True),
            "demo.us_benchmark.1d": bench,
            "demo.us_financial_facts": pd.DataFrame(facts),
            "demo.us_industry": pd.DataFrame(industries),
        },
        pd.DataFrame(members),
        metadata,
    )


def seed_demo(
    settings: Settings, *, force: bool = False, full_libraries: bool = False
) -> dict:
    """幂等生成专用 demo 命名空间，force 重新核验并生成同一内容，保留所有已有事实。"""
    from qrs.data.assets.index import DataIndex

    settings.ensure_directories()
    tables, members, metadata = synthetic_tables()
    if full_libraries:
        from .demo_library_fixture import library_tables

        tables, members, metadata = library_tables()
    version = metadata["version"]
    registry = DataIndex(settings)
    feeds = {}
    for feed_id, frame in tables.items():
        existing = registry._rows(
            "SELECT * FROM feed_revisions WHERE feed_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (feed_id,),
        )
        if existing:
            manifest = read_json(
                __import__("pathlib").Path(existing[0]["path"]) / "manifest.json"
            )
            if not any(
                ref.get("demo_version") == version
                for ref in manifest.get("source_refs", [])
            ):
                raise ValueError("demo 命名空间已有未知来源，拒绝覆盖")
        result = merge_feed(
            settings,
            feed_id,
            frame,
            get_feed(feed_id).contract(),
            eligibility="research",
            source_refs=[{"demo_version": version, "seed": SEED, "synthetic": True}],
        )
        feeds[feed_id] = result["revision"]
    _, universe = build_pit_universe_from_table(
        settings,
        "demo-us-history",
        members,
        source_refs=[{"demo_version": version, "seed": SEED}],
    )
    result = {
        **metadata,
        "feeds": feeds,
        "universe": f"demo-us-history@{universe['revision']}",
        "force_verified": force,
    }
    write_json(settings.storage_root / "demo/manifest.json", result)
    return result
