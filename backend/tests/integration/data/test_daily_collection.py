"""跨任务验证日线采集范围、失败恢复、冻结版本与上游请求次数。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Lock

import pandas as pd
import pytest

from qrs.config import Settings
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines.daily_collection import collect_daily


def test_coverage_resume_concurrency_and_revision(tmp_path):
    """两个并发请求复用已完成交易日，修订旧日后原版本仍可离线复现。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    feed = "demo.us_equity.1d.raw"
    calls = []
    mutex = Lock()
    start = date(2024, 1, 2)
    middle = date(2024, 1, 4)
    end = date(2024, 1, 6)
    price = 10.0
    fail_once = {"B"}

    def fetch(symbol, first, last):
        """返回实际请求日期的确定性日线，模拟一次上游故障。"""
        with mutex:
            calls.append((symbol, first, last))
            if symbol in fail_once:
                fail_once.remove(symbol)
                raise OSError("上游暂时离线")
        stamps = pd.date_range(
            first, last, inclusive="left", tz="America/New_York", freq="B"
        ) + pd.Timedelta(hours=16)
        return pd.DataFrame(
            {
                "symbol": symbol,
                "timestamp": stamps,
                "available_at": stamps + pd.Timedelta(hours=price - 10),
                "open": price,
                "close": price,
                "high": price,
                "low": price,
                "volume": 100,
            }
        ), {"source": "fixture", "close": price}

    def collect(symbols, left, right, reason=None):
        """调用与私有适配器相同的采集入口。"""
        return collect_daily(
            settings, feed, symbols, left, right, fetch, revision_reason=reason
        )

    with pytest.raises(OSError):
        collect(["A", "B"], start, middle)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: collect(["A", "B"], start, middle), range(2)))
    assert calls == [("A", start, middle), ("B", start, middle), ("B", start, middle)]
    assert results[0]["revision"] == results[1]["revision"]
    frozen = results[0]["revision"]
    collect(["A", "B"], start, end)
    assert calls[-2:] == [("A", middle, end), ("B", middle, end)]
    assert collect(["A", "B"], start, end)["requests"] == []
    with pytest.raises(ValueError, match="资格不足"):
        collect_daily(settings, feed, ["A"], start, end, fetch, eligibility="research")
    price = 11.0
    updated = collect(["A"], start, date(2024, 1, 3), "上游更正")
    assert updated["revision"] != frozen and calls[-1] == ("A", start, date(2024, 1, 3))
    registry = DataIndex(settings)
    for revision, expected in [(frozen, 10.0), (updated["revision"], 11.0)]:
        actual = read_feed_frame(
            registry,
            feed,
            revision,
            symbols=["A"],
            start=str(start),
            end_exclusive="2024-01-03",
        )
        assert actual.close.tolist() == [expected]
    assert len(calls) == 6
