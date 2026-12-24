"""通过公开 REST 分页保存 Binance 原件，再经标准源门禁发布固定范围历史。

成交、标记价和资金费分别读取真实端点；无历史成员证据时只声明固定研究范围。
下载复用供应商传输策略，不访问账户或交易端点。
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

import pandas as pd
import requests

from qrs.config import Settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import DataFeedDefinition, get_feed
from qrs.data.quality.continuous_grid import STEPS, continuous_starts
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import sha256_file, write_json


def parse_klines(
    rows: list[list[Any]], symbol: str, definition: DataFeedDefinition
) -> pd.DataFrame:
    """保留供应商毫秒起止和十进制原文，排除标记价占位成交量。"""
    records = []
    step = STEPS[definition.frequency]
    for row in rows:
        if len(row) != 12:
            raise ValueError("Binance K线字段数量与协议不符")
        start = pd.Timestamp(row[0], unit="ms", tz="UTC")
        end = pd.Timestamp(row[6] + 1, unit="ms", tz="UTC")
        if end - start != step:
            raise ValueError("Binance K线起止与请求频率不符")
        record = dict(
            symbol=symbol,
            timestamp=start,
            bar_start=start,
            bar_end=end,
            available_at=end,
            source_open_time_ms=row[0],
            source_close_time_ms=row[6],
            source_values_json=json.dumps(row),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
        )
        if definition.topic != "usdt_mark":
            try:
                count = Decimal(str(row[8]))
            except InvalidOperation:
                raise ValueError("Binance 成交笔数必须是非负整数") from None
            if (
                isinstance(row[8], bool)
                or not count.is_finite()
                or count < 0
                or count != count.to_integral_value()
            ):
                raise ValueError("Binance 成交笔数必须是非负整数")
            record.update(
                volume=float(row[5]),
                amt=float(row[7]),
                trade_count=int(count),
                taker_base_volume=float(row[9]),
                taker_quote_volume=float(row[10]),
            )
        records.append(record)
    return pd.DataFrame(records)


def parse_funding(rows: list[dict[str, Any]], symbol: str) -> pd.DataFrame:
    """归档可缺标记价。供应商明确给出的价格必须有效，不能混入缺失样本。"""
    records = []
    for row in rows:
        if row["symbol"] != symbol:
            raise ValueError("Binance 费率返回了其他合约")
        raw_mark = row.get("markPrice")
        if isinstance(raw_mark, bool) or isinstance(row["fundingRate"], bool):
            raise ValueError("Binance 结算标记价和费率不能为布尔值")
        mark = float(raw_mark) if raw_mark is not None else None
        rate = float(row["fundingRate"])
        if not math.isfinite(rate) or (
            mark is not None and (not math.isfinite(mark) or mark <= 0)
        ):
            raise ValueError("Binance 结算标记价或费率无效")
        at = pd.Timestamp(row["fundingTime"], unit="ms", tz="UTC")
        records.append(
            dict(
                symbol=symbol,
                timestamp=at,
                available_at=at,
                funding_rate=rate,
                mark_price=mark,
                source_values_json=json.dumps(row),
            )
        )
    return pd.DataFrame(records)


def collect_history(
    settings: Settings,
    feed_id: str,
    symbols: list[str],
    start: str,
    end_exclusive: str,
    *,
    session: requests.Session | None = None,
    archive: bool = False,
    spot_mirror: bool = False,
) -> dict[str, Any]:
    """分页下载完整显式范围，先核验边界及连续覆盖，再原子发布到 DataFeed。"""
    definition = get_feed(feed_id, settings)
    if archive and spot_mirror or spot_mirror and definition.topic != "spot":
        raise ValueError("现货镜像仅适用于现货 REST，不能与官方归档同时选择")
    if (
        definition.provider != "binance"
        or not symbols
        or len(set(symbols)) != len(symbols)
    ):
        raise ValueError("Binance 采集要求其已登记源和非空唯一标的")
    if any(
        not s.isalnum() or not s.endswith("USDT") or s != s.upper() for s in symbols
    ):
        raise ValueError("本入口只支持显式声明的 USDT 交易对")
    left, right = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end_exclusive, tz="UTC")
    if left >= right or right > pd.Timestamp.now(tz="UTC"):
        raise ValueError("采集范围须非空且全部已经结束")
    funding = definition.data_kind == "funding_rate"
    expected = None if funding else continuous_starts(left, right, definition.frequency)
    base = (
        "https://api.binance.com/api/v3/klines"
        if definition.topic == "spot"
        else "https://fapi.binance.com/fapi/v1/"
    )
    if definition.topic != "spot":
        base += (
            "fundingRate"
            if funding
            else "markPriceKlines"
            if definition.topic == "usdt_mark"
            else "klines"
        )
    if spot_mirror and definition.topic == "spot":
        base = base.replace("api.binance.com", "data-api.binance.vision")
    directory = settings.storage_root / "data_ops/binance" / uuid4().hex
    directory.mkdir(parents=True)
    owned = session is None
    session = session or build_http_session("binance", settings)
    frames, sources, coverage = [], [], []
    try:
        for symbol in symbols:
            cursor, stop = left.value // 1_000_000, right.value // 1_000_000
            rows: list[Any] = []
            previous = None
            if archive:
                from .archive import archive_rows

                rows, refs = archive_rows(
                    session, directory, definition, symbol, left, right
                )
                sources.extend(refs)
            while cursor < stop and not archive:
                params: dict[str, str | int] = dict(
                    symbol=symbol,
                    startTime=int(cursor),
                    endTime=int(stop - 1),
                    limit=1000,
                )
                if not funding:
                    params["interval"] = definition.frequency
                response = session.get(base, params=params)
                response.raise_for_status()
                page = response.json()
                if not isinstance(page, list):
                    raise ValueError("Binance 返回了非列表历史响应")
                path = directory / f"{symbol}-{cursor}.json"
                write_json(path, dict(url=base, request=params, rows=page))
                sources.append(
                    dict(
                        raw_path=str(path.relative_to(settings.storage_root)),
                        sha256=sha256_file(path),
                    )
                )
                if not page:
                    break
                times = [int(r["fundingTime"] if funding else r[0]) for r in page]
                if (
                    times != sorted(set(times))
                    or times[0] < cursor
                    or times[-1] >= stop
                    or previous is not None
                    and times[0] <= previous
                ):
                    raise ValueError("Binance 分页重复、逆序或越界")
                rows.extend(page)
                previous = times[-1]
                cursor = previous + 1
            frame = (
                parse_funding(rows, symbol)
                if funding
                else parse_klines(rows, symbol, definition)
            )
            if frame.empty:
                raise ValueError(f"Binance {symbol} 请求范围无事实")
            if not funding and not pd.DatetimeIndex(frame.timestamp).equals(expected):
                raise ValueError(
                    f"Binance {symbol} 请求范围覆盖不足；不能推定上市、下架或停机原因"
                )
            frames.append(frame)
            coverage.append(
                dict(
                    symbol=symbol,
                    rows=len(frame),
                    first=str(frame.timestamp.min()),
                    last=str(frame.timestamp.max()),
                    membership="explicit_fixed_scope",
                    historical_listing_status="unverified",
                )
            )
        result = merge_feed(
            settings,
            feed_id,
            pd.concat(frames, ignore_index=True),
            definition.contract(),
            source_refs=sources,
            eligibility="research",
        )
        write_json(
            directory / "coverage.json",
            dict(
                feed_id=feed_id,
                start=str(left),
                end_exclusive=str(right),
                coverage=coverage,
                funding_coverage="observed_settlements; schedule unverified"
                if funding
                else None,
                availability="close assumed; publication vintage unavailable",
                result=result,
                completed_at=datetime.now(UTC).isoformat(),
            ),
        )
        return {**result, "coverage": str(directory / "coverage.json")}
    finally:
        if owned:
            session.close()
