"""把 Massive 官方 REST 和 OpenBB 获取器转换为可审计的来源快照。

这里保留供应商结果并生成便于检查的类型化表；研究资格由专用审计和读取合同
决定，OpenBB 日线的双口径桥接与宏观历史语义分别由对应模块负责。
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import subprocess
import sys
import warnings
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import numpy as np
import pandas as pd

from qrs.config import Settings
from qrs.data.transport.provider_transport import AlpacaHttp, MassiveHttp, wait_for_slot

from .provider_contracts import (
    AlpacaBarsQuery,
    AlpacaWindowBarsQuery,
    DeribitChainQuery,
    FredHistoryQuery,
    FredSeriesQuery,
    IbkrBarsQuery,
    IngestRequest,
    MassiveBarsQuery,
    MassiveNewsQuery,
    MassiveSecurityMasterQuery,
    MassiveTickerDetailsQuery,
    OpenBBEquityQuery,
    RequestChunk,
    SecFilingsQuery,
    SecFinancialQuery,
    SecIndustryQuery,
)


def provider_versions(
    source: str, *, official_fred: bool = False, official_sec: bool = False
) -> dict[str, str]:
    """记录实际安装版本；缺少可选依赖时给出可执行安装提示。"""
    package_source = "yfinance" if source == "openbb_yfinance" else source
    packages = (
        ["requests"]
        if source in {"massive", "alpaca", "deribit"} or official_fred or official_sec
        else ["openbb-core", f"openbb-{package_source}"]
    )
    if source == "openbb_yfinance":
        packages.extend(["yfinance", "curl-cffi"])
    if source == "ibkr":
        packages = ["ibapi", "vnpy", "vnpy_ib", "exchange-calendars"]
    if official_sec:
        packages.append("lxml")
    try:
        return {name: importlib.metadata.version(name) for name in packages}
    except importlib.metadata.PackageNotFoundError:
        if source == "ibkr":
            raise RuntimeError(
                "缺少 IBKR 依赖，安装步骤见 README 的官方 API 接入说明"
            ) from None
        raise RuntimeError(
            "缺少数据源依赖，请在 backend 执行 uv sync --extra data --inexact"
        ) from None


def _massive_url(value: str) -> str:
    """限定分页链接目的地，并移除 URL 中的凭据，认证只使用 Header。"""
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.netloc != "api.massive.com":
        raise ValueError("Massive 分页链接指向未允许的主机")
    if not parts.path.startswith("/v2/aggs/ticker/") or parts.fragment:
        raise ValueError("Massive 分页链接不是允许的聚合接口")
    query = [
        (key, val) for key, val in parse_qsl(parts.query) if key.lower() != "apikey"
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _massive_reference_url(value: str) -> str:
    """限定证券目录分页到官方接口，并移除查询字符串中的凭据。"""
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or parts.netloc != "api.massive.com"
        or parts.path != "/v3/reference/tickers"
        or parts.fragment
    ):
        raise ValueError("Massive 证券目录分页链接非法")
    query = [
        (key, val) for key, val in parse_qsl(parts.query) if key.lower() != "apikey"
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _massive_ticker_details_url(value: str, symbol: str) -> str:
    """限定 Ticker Overview 请求到单一官方代码路径。"""
    parts = urlsplit(value)
    expected = f"/v3/reference/tickers/{quote(symbol, safe='')}"
    if (
        parts.scheme != "https"
        or parts.netloc != "api.massive.com"
        or unquote(parts.path) != unquote(expected)
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Massive Ticker Overview URL 非法")
    return urlunsplit((parts.scheme, parts.netloc, expected, "", ""))


def _massive_news_url(value: str) -> str:
    """限定新闻分页到官方接口，并移除查询字符串中的凭据。"""
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or parts.netloc != "api.massive.com"
        or parts.path != "/v2/reference/news"
        or parts.fragment
    ):
        raise ValueError("Massive 新闻分页链接非法")
    query = [
        (key, val) for key, val in parse_qsl(parts.query) if key.lower() != "apikey"
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _massive(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
    secrets: dict[str, str],
) -> dict[str, Any]:
    """逐页保存完整聚合结果，并拒绝页循环与供应商身份冲突。"""
    if "MASSIVE_API_KEY" not in secrets:
        raise ValueError("缺少 MASSIVE_API_KEY，请配置 工作区 .env 或环境变量")
    client = MassiveHttp(
        settings,
        secrets["MASSIVE_API_KEY"],
        request.timeout_seconds,
        request.max_attempts,
    )
    query = request.query
    if not isinstance(query, MassiveBarsQuery):
        raise TypeError("Massive 获取器只接受 MassiveBarsQuery")
    timespan = "minute" if query.interval == "1m" else "hour"
    url = (
        f"https://api.massive.com/v2/aggs/ticker/{chunk.subject}/range/1/{timespan}/"
        f"{chunk.start}/{chunk.end_exclusive - timedelta(days=1)}"
    )
    params: dict[str, Any] | None = {"adjusted": "false", "sort": "asc", "limit": 50000}
    seen: set[str] = set()
    pages = []
    try:
        while url:
            url = _massive_url(url)
            if url in seen:
                raise ValueError("Massive 分页链接重复，拒绝发布不完整数据")
            seen.add(url)
            payload = client.get(url, params)
            if (
                payload.get("ticker") != chunk.subject
                or payload.get("adjusted") is not False
            ):
                raise ValueError("Massive 返回的标的或复权口径与请求不一致")
            rows = payload.get("results", [])
            if not isinstance(rows, list) or payload.get("resultsCount") != len(rows):
                raise ValueError("Massive 返回记录数与 resultsCount 不一致")
            next_url = payload.get("next_url")
            if next_url is not None:
                next_url = _massive_url(next_url)
                payload["next_url"] = next_url
            pages.append(payload)
            url, params = next_url or "", None
    finally:
        client.close()
    return {"capture_level": "raw_response", "pages": pages, "warnings": []}


def _massive_security_master(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
    secrets: dict[str, str],
) -> dict[str, Any]:
    """分页获取单日完整目录或冻结的公司证券类型子集。"""
    if "MASSIVE_API_KEY" not in secrets:
        raise ValueError("缺少 MASSIVE_API_KEY，请配置 工作区 .env 或环境变量")
    query = request.query
    if not isinstance(query, MassiveSecurityMasterQuery):
        raise TypeError("Massive 证券目录获取器只接受 MassiveSecurityMasterQuery")
    client = MassiveHttp(
        settings,
        secrets["MASSIVE_API_KEY"],
        request.timeout_seconds,
        request.max_attempts,
    )
    pages: list[dict[str, Any]] = []
    seen_tickers: set[str] = set()
    streams: list[dict[str, Any]] = []
    try:
        requested_types: list[str | None] = query.security_types or [None]
        for security_type in requested_types:
            seen_urls: set[str] = set()
            url = "https://api.massive.com/v3/reference/tickers"
            params: dict[str, Any] | None = {
                "market": query.market,
                "locale": query.locale,
                "active": "true",
                "date": chunk.subject,
                "limit": query.page_size,
                "sort": "ticker",
                "order": "asc",
            }
            if security_type is not None:
                params["type"] = security_type
            first_page = len(pages)
            while url:
                url = _massive_reference_url(url)
                if url in seen_urls:
                    raise ValueError("Massive 证券目录分页链接重复")
                seen_urls.add(url)
                payload = client.get(url, params)
                rows = payload.get("results", [])
                if not isinstance(rows, list):
                    raise ValueError("Massive 证券目录 results 不是列表")
                if payload.get("count") is not None and payload["count"] != len(rows):
                    raise ValueError("Massive 证券目录返回数量不匹配")
                for row in rows:
                    ticker = row.get("ticker")
                    if not isinstance(ticker, str) or not ticker:
                        raise ValueError("Massive 证券目录缺少 ticker")
                    if ticker in seen_tickers:
                        raise ValueError("Massive 证券目录跨页 ticker 重复")
                    if (
                        row.get("market") != query.market
                        or row.get("locale") != query.locale
                        or row.get("active") is not True
                        or (
                            security_type is not None
                            and row.get("type") != security_type
                        )
                    ):
                        raise ValueError("Massive 证券目录返回记录超出冻结范围")
                    seen_tickers.add(ticker)
                next_url = payload.get("next_url")
                if next_url:
                    next_url = _massive_reference_url(next_url)
                    payload["next_url"] = next_url
                pages.append(payload)
                url, params = next_url or "", None
            streams.append(
                {
                    "security_type": security_type,
                    "first_page": first_page,
                    "page_count": len(pages) - first_page,
                }
            )
    finally:
        client.close()
    return {
        "capture_level": "raw_response",
        "pages": pages,
        "request_streams": streams,
        "warnings": [],
    }


def _massive_ticker_details(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
    secrets: dict[str, str],
) -> dict[str, Any]:
    """获取单个历史 Ticker Overview，并严格核对请求身份。"""
    if "MASSIVE_API_KEY" not in secrets:
        raise ValueError("缺少 MASSIVE_API_KEY，请配置 工作区 .env 或环境变量")
    query = request.query
    if not isinstance(query, MassiveTickerDetailsQuery):
        raise TypeError("Massive Ticker Overview 获取器收到错误查询类型")
    client = MassiveHttp(
        settings,
        secrets["MASSIVE_API_KEY"],
        request.timeout_seconds,
        request.max_attempts,
    )
    url = _massive_ticker_details_url(
        f"https://api.massive.com/v3/reference/tickers/{quote(chunk.subject, safe='')}",
        chunk.subject,
    )
    try:
        payload = client.get(url, {"date": chunk.start.isoformat()})
    finally:
        client.close()
    row = payload.get("results")
    if not isinstance(row, dict) or row.get("ticker") != chunk.subject:
        raise ValueError("Massive Ticker Overview 返回身份不一致")
    if row.get("market") != query.market or row.get("locale") != query.locale:
        raise ValueError("Massive Ticker Overview 返回市场不一致")
    warnings = ["历史市值及股本字段的公开可用时间尚未按 SEC accepted_at 校正"]
    if row.get("market_cap") is None:
        warnings.append("供应商未提供历史市值；保留历史股本供下游显式重建")
    return {
        "capture_level": "raw_response",
        "response": payload,
        "warnings": warnings,
    }


def _massive_news(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
    secrets: dict[str, str],
) -> dict[str, Any]:
    """分页获取一个自然月的全市场新闻，保留完整供应商响应。"""
    if "MASSIVE_API_KEY" not in secrets:
        raise ValueError("缺少 MASSIVE_API_KEY，请配置 工作区 .env 或环境变量")
    query = request.query
    if not isinstance(query, MassiveNewsQuery):
        raise TypeError("Massive 新闻获取器收到错误查询类型")
    client = MassiveHttp(
        settings,
        secrets["MASSIVE_API_KEY"],
        request.timeout_seconds,
        request.max_attempts,
    )
    url = "https://api.massive.com/v2/reference/news"
    params: dict[str, Any] | None = {
        "published_utc.gte": chunk.start.isoformat(),
        "published_utc.lt": chunk.end_exclusive.isoformat(),
        "order": "asc",
        "sort": "published_utc",
        "limit": query.page_size,
    }
    pages: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()
    try:
        while url:
            url = _massive_news_url(url)
            if url in seen_urls:
                raise ValueError("Massive 新闻分页链接重复")
            seen_urls.add(url)
            payload = client.get(url, params)
            rows = payload.get("results", [])
            if not isinstance(rows, list):
                raise ValueError("Massive 新闻 results 不是列表")
            if payload.get("count") is not None and payload["count"] != len(rows):
                raise ValueError("Massive 新闻返回数量不匹配")
            for row in rows:
                article_id = row.get("id")
                published = pd.Timestamp(row.get("published_utc"))
                if (
                    not isinstance(article_id, str)
                    or not article_id
                    or article_id in seen_ids
                    or published.tzinfo is None
                    or not pd.Timestamp(chunk.start, tz="UTC")
                    <= published
                    < pd.Timestamp(chunk.end_exclusive, tz="UTC")
                    or not isinstance(row.get("tickers"), list)
                ):
                    raise ValueError("Massive 新闻身份、时刻或关联代码非法")
                seen_ids.add(article_id)
            next_url = payload.get("next_url")
            if next_url:
                next_url = _massive_news_url(next_url)
                payload["next_url"] = next_url
            pages.append(payload)
            url, params = next_url or "", None
    finally:
        client.close()
    return {
        "capture_level": "raw_response",
        "pages": pages,
        "warnings": [],
    }


def _alpaca(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
    secrets: dict[str, str],
    *,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    """按冻结 feed 读取同范围标的全部分页，并核对返回证券身份。"""
    required = {"ALPACA_API_KEY", "ALPACA_API_SECRET"}
    if missing := sorted(required - secrets.keys()):
        raise ValueError(f"缺少 Alpaca 凭据: {missing}")
    query = request.query
    if not isinstance(query, (AlpacaBarsQuery, AlpacaWindowBarsQuery)):
        raise TypeError("Alpaca 获取器只接受 Alpaca 行情查询")
    selected = symbols or [chunk.subject]
    client = AlpacaHttp(
        settings,
        secrets["ALPACA_API_KEY"],
        secrets["ALPACA_API_SECRET"],
        request.timeout_seconds,
        request.max_attempts,
    )
    url = "https://data.alpaca.markets/v2/stocks/bars"
    params: dict[str, Any] = {
        "symbols": ",".join(selected),
        "timeframe": "1Min" if query.interval == "1m" else "1Day",
        "start": (
            pd.Timestamp(chunk.start, tz="America/New_York").isoformat()
            if query.interval == "1m"
            else chunk.start.isoformat()
        ),
        "end": (
            (chunk.end_exclusive - timedelta(days=1)).isoformat()
            if query.interval == "1d"
            else pd.Timestamp(chunk.end_exclusive, tz="America/New_York").isoformat()
        ),
        "feed": query.feed,
        "adjustment": query.adjustment,
        "asof": query.asof if isinstance(query.asof, str) else query.asof.isoformat(),
        "currency": "USD",
        "sort": "asc",
        "limit": 10000,
    }
    pages: list[dict[str, Any]] = []
    seen_tokens: set[str] = set()
    try:
        while True:
            payload = client.get(url, params)
            bars = payload["bars"]
            if set(bars) - set(selected):
                raise ValueError("Alpaca 返回了未请求的标的")
            pages.append(payload)
            token = payload.get("next_page_token")
            if token is None:
                break
            if not isinstance(token, str) or not token or token in seen_tokens:
                raise ValueError("Alpaca 分页令牌无效或重复")
            seen_tokens.add(token)
            params = {**params, "page_token": token}
    finally:
        client.close()
    result = {"capture_level": "raw_response", "pages": pages, "warnings": []}
    if symbols is not None:
        result["request_symbols"] = selected
    return result


def fetch_alpaca_daily_batch(
    settings: Settings,
    request: IngestRequest,
    chunks: list[RequestChunk],
    secrets: dict[str, str],
) -> dict[str, Any]:
    """同日线区间一次请求最多50只，逐证券原件保留完整批次响应及请求范围。"""
    if (
        not isinstance(request.query, AlpacaBarsQuery)
        or request.query.interval != "1d"
        or not 1 <= len(chunks) <= 50
        or len({(row.start, row.end_exclusive) for row in chunks}) != 1
        or len({row.subject for row in chunks}) != len(chunks)
    ):
        raise ValueError("Alpaca 日线批次必须具有相同日期边界与唯一证券")
    payload = _alpaca(
        settings, request, chunks[0], secrets, symbols=[row.subject for row in chunks]
    )
    payload["retrieved_at"] = datetime.now(UTC).isoformat()
    return payload


async def _openbb_call(
    request: IngestRequest, chunk: RequestChunk, secrets: dict[str, str]
) -> Any:
    """调用锁定版本的具体 Fetcher，并将截止时间作用于整个异步调用。"""
    query = request.query
    params: dict[str, Any] = {
        "start_date": chunk.start.isoformat(),
        "end_date": (chunk.end_exclusive - timedelta(days=1)).isoformat(),
        "use_cache": False,
    }
    call: Awaitable[Any]
    if isinstance(query, FredSeriesQuery):
        from openbb_fred.models.series import FredSeriesFetcher

        if "FRED_API_KEY" not in secrets:
            raise ValueError("缺少 FRED_API_KEY，请配置 工作区 .env 或环境变量")
        params.update(symbol=chunk.subject, limit=100000)
        call = FredSeriesFetcher.fetch_data(
            params, {"fred_api_key": secrets["FRED_API_KEY"]}
        )
    elif isinstance(query, SecFilingsQuery):
        from openbb_sec.models.company_filings import SecCompanyFilingsFetcher

        params.update(
            cik=chunk.subject, form_type=",".join(query.form_types), limit=None
        )
        call = SecCompanyFilingsFetcher.fetch_data(params, {})
    else:
        raise ValueError("该查询类型不属于 OpenBB 获取入口")
    return await asyncio.wait_for(call, timeout=request.timeout_seconds)


def fetch_chunk(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
    secrets: dict[str, str],
    artifact_root: Any = None,
) -> dict[str, Any]:
    """获取单块来源结果，完整保留 OpenBB 标准化字段与额外元数据。"""
    if isinstance(request.query, DeribitChainQuery):
        from qrs.data.sources.crypto.deribit.deribit import fetch_chain

        return fetch_chain(settings, request, chunk)
    if isinstance(request.query, SecIndustryQuery):
        from qrs.data.sources.us.sec.sec_industry import fetch_industry

        return fetch_industry(settings, request, chunk)
    if isinstance(request.query, SecFinancialQuery):
        from qrs.data.sources.us.sec.sec import fetch_financial

        if artifact_root is None:
            raise ValueError("SEC 多工件获取必须提供暂存根目录")
        return fetch_financial(settings, request, chunk, artifact_root)
    if isinstance(request.query, IbkrBarsQuery):
        from qrs.data.sources.multi.ibkr.ibkr import fetch_history as fetch_ibkr_history

        return fetch_ibkr_history(settings, request, chunk)
    if isinstance(request.query, FredHistoryQuery):
        from qrs.data.sources.us.fred.fred import fetch_history

        payload = fetch_history(settings, request, chunk, secrets)
    elif isinstance(request.query, OpenBBEquityQuery):
        wait_for_slot(settings, request.source_id, 1.0)
        result_process = subprocess.run(
            [sys.executable, "-m", "qrs.data.sources.multi.openbb.openbb_worker"],
            input=json.dumps(
                {
                    "symbol": chunk.subject,
                    "start_date": chunk.start.isoformat(),
                    "end_date": (chunk.end_exclusive - timedelta(days=1)).isoformat(),
                    "interval": "1d",
                    "include_actions": True,
                    "extended_hours": False,
                }
            ),
            capture_output=True,
            text=True,
            timeout=request.timeout_seconds,
        )
        if result_process.returncode:
            raise RuntimeError(
                f"OpenBB Yahoo 获取失败: {result_process.stderr[-2000:]}"
            )
        payload = json.loads(result_process.stdout)
        if result_process.stderr.strip():
            payload["warnings"].append(result_process.stderr.strip())
    elif isinstance(request.query, MassiveSecurityMasterQuery):
        payload = _massive_security_master(settings, request, chunk, secrets)
    elif isinstance(request.query, MassiveTickerDetailsQuery):
        payload = _massive_ticker_details(settings, request, chunk, secrets)
    elif isinstance(request.query, MassiveNewsQuery):
        payload = _massive_news(settings, request, chunk, secrets)
    elif isinstance(request.query, MassiveBarsQuery):
        payload = _massive(settings, request, chunk, secrets)
    elif isinstance(request.query, (AlpacaBarsQuery, AlpacaWindowBarsQuery)):
        payload = _alpaca(settings, request, chunk, secrets)
    else:
        wait_for_slot(settings, request.source_id, 1.0)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = asyncio.run(_openbb_call(request, chunk, secrets))
        rows = result.result if hasattr(result, "result") else result
        metadata = result.metadata if hasattr(result, "metadata") else {}
        if not isinstance(rows, list):
            raise TypeError("OpenBB 返回了未支持的结果类型")
        if isinstance(request.query, FredSeriesQuery) and len(rows) >= 100000:
            raise ValueError("FRED 结果达到返回上限，请缩小请求区间后重新建库")
        payload = {
            "capture_level": "provider_normalized",
            "records": [row.model_dump(mode="json") for row in rows],
            "metadata": metadata,
            "warnings": [str(item.message) for item in caught],
        }
    payload["retrieved_at"] = datetime.now(UTC).isoformat()
    return payload


def normalize_chunk(
    request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> pd.DataFrame:
    """生成来源级检查表；所有数据仅承诺在本次获取时已可取得。"""
    query = request.query
    if isinstance(query, DeribitChainQuery):
        from qrs.data.sources.crypto.deribit.deribit import normalize_chain

        return normalize_chain(request, chunk, payload)
    if isinstance(query, IbkrBarsQuery):
        from qrs.data.sources.multi.ibkr.ibkr import normalize_history

        return normalize_history(request, chunk, payload)
    if isinstance(query, SecIndustryQuery):
        from qrs.data.sources.us.sec.sec_industry import normalize_industry

        return normalize_industry(request, chunk, payload)
    if isinstance(query, SecFinancialQuery):
        from qrs.data.sources.us.sec.sec import normalize_financial

        return normalize_financial(request, chunk, payload)
    if (
        isinstance(query, MassiveBarsQuery)
        and payload.get("capture_level") == "reconciled_raw_response"
    ):
        from qrs.data.sources.us.massive.massive_update import (
            normalize_reconciled_chunk,
        )

        return normalize_reconciled_chunk(request, chunk, payload)
    if isinstance(query, FredHistoryQuery):
        from qrs.data.sources.us.fred.fred import normalize_history

        frame = normalize_history(request, chunk, payload)
        validate_chunk(request, chunk, frame)
        return frame
    if isinstance(query, MassiveSecurityMasterQuery):
        rows = [row for page in payload["pages"] for row in page.get("results", [])]
        fields = [
            "ticker",
            "name",
            "market",
            "locale",
            "primary_exchange",
            "type",
            "active",
            "currency_name",
            "cik",
            "composite_figi",
            "share_class_figi",
            "delisted_utc",
            "last_updated_utc",
        ]
        frame = pd.DataFrame(
            [{field: row.get(field) for field in fields} for row in rows],
            columns=fields,
        ).rename(columns={"ticker": "source_symbol", "type": "security_type"})
        frame.insert(0, "reference_date", chunk.start)
        frame = frame.sort_values("source_symbol").reset_index(drop=True)
        frame["retrieved_at"] = payload["retrieved_at"]
        frame["available_at"] = payload["retrieved_at"]
        validate_chunk(request, chunk, frame)
        return frame
    if isinstance(query, MassiveTickerDetailsQuery):
        row = payload["response"]["results"]
        fields = [
            "ticker",
            "name",
            "market",
            "locale",
            "primary_exchange",
            "type",
            "active",
            "currency_name",
            "cik",
            "composite_figi",
            "share_class_figi",
            "market_cap",
            "share_class_shares_outstanding",
            "weighted_shares_outstanding",
            "round_lot",
            "last_updated_utc",
        ]
        frame = pd.DataFrame(
            [{field: row.get(field) for field in fields}], columns=fields
        ).rename(columns={"ticker": "source_symbol", "type": "security_type"})
        frame.insert(0, "reference_date", chunk.start)
        frame["retrieved_at"] = payload["retrieved_at"]
        frame["available_at"] = payload["retrieved_at"]
        validate_chunk(request, chunk, frame)
        return frame
    if isinstance(query, MassiveNewsQuery):
        selected = set(query.symbols)
        records = []
        for page in payload["pages"]:
            for row in page.get("results", []):
                publisher = row.get("publisher") or {}
                for symbol in sorted(set(row["tickers"]) & selected):
                    records.append(
                        {
                            "article_id": row["id"],
                            "source_symbol": symbol,
                            "published_at": row["published_utc"],
                            "title": row.get("title"),
                            "description": row.get("description"),
                            "article_url": row.get("article_url"),
                            "publisher_name": publisher.get("name"),
                            "keywords_json": json.dumps(
                                row.get("keywords", []),
                                ensure_ascii=False,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                        }
                    )
        frame = pd.DataFrame(
            records,
            columns=[
                "article_id",
                "source_symbol",
                "published_at",
                "title",
                "description",
                "article_url",
                "publisher_name",
                "keywords_json",
            ],
        )
        frame["published_at"] = pd.to_datetime(
            frame["published_at"], utc=True, errors="raise"
        )
        frame = frame.sort_values(
            ["published_at", "article_id", "source_symbol"], kind="stable"
        ).reset_index(drop=True)
        frame["retrieved_at"] = payload["retrieved_at"]
        frame["available_at"] = frame["published_at"]
        validate_chunk(request, chunk, frame)
        return frame
    if isinstance(query, (MassiveBarsQuery, AlpacaBarsQuery, AlpacaWindowBarsQuery)):
        if isinstance(query, MassiveBarsQuery):
            rows = [row for page in payload["pages"] for row in page.get("results", [])]
        else:
            rows = [
                row
                for page in payload["pages"]
                for row in page.get("bars", {}).get(chunk.subject, [])
            ]
        records = [
            {
                "source_symbol": chunk.subject,
                "bar_start": row["t"],
                "open": row["o"],
                "high": row["h"],
                "low": row["l"],
                "close": row["c"],
                "volume": row["v"],
                "vwap": row.get("vw"),
                "transactions": row.get("n"),
            }
            for row in rows
        ]
        frame = pd.DataFrame(
            records,
            columns=[
                "source_symbol",
                "bar_start",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "vwap",
                "transactions",
            ],
        )
        frame["bar_start"] = pd.to_datetime(
            frame["bar_start"],
            unit="ms" if isinstance(query, MassiveBarsQuery) else None,
            utc=True,
        )
        duration = {
            "1m": timedelta(minutes=1),
            "1h": timedelta(hours=1),
            "1d": timedelta(days=1),
        }[query.interval]
        frame["bar_end"] = frame["bar_start"] + duration
        frame["session_date"] = (
            frame["bar_start"].dt.tz_convert("America/New_York").dt.date
        )
        frame = frame.loc[
            (frame["session_date"] >= chunk.start)
            & (frame["session_date"] < chunk.end_exclusive)
        ].reset_index(drop=True)
    elif isinstance(query, OpenBBEquityQuery):
        from qrs.data.sources.multi.openbb.openbb_daily import normalize_daily_pair

        frame = normalize_daily_pair(payload, chunk.subject)
    elif isinstance(query, FredSeriesQuery):
        frame = pd.DataFrame(
            [
                {
                    "series_id": chunk.subject,
                    "date": row["date"],
                    "value": row[chunk.subject],
                }
                for row in payload["records"]
            ],
            columns=["series_id", "date", "value"],
        )
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        metadata = payload["metadata"].get(chunk.subject, {})
        for field in ("units", "frequency", "seasonal_adjustment"):
            if not metadata.get(field):
                raise ValueError(f"FRED 来源元数据缺少 {field}")
            frame[field] = metadata[field]
    else:
        frame = pd.DataFrame(
            [
                {
                    "cik": chunk.subject,
                    "filing_date": row["filing_date"],
                    "accession_number": row["accession_number"],
                    "report_type": row["report_type"],
                    "report_url": row["report_url"],
                    "accepted_date": row.get("accepted_date"),
                }
                for row in payload["records"]
            ],
            columns=[
                "cik",
                "filing_date",
                "accession_number",
                "report_type",
                "report_url",
                "accepted_date",
            ],
        )
        frame["filing_date"] = pd.to_datetime(frame["filing_date"]).dt.date
    frame["retrieved_at"] = payload["retrieved_at"]
    frame["available_at"] = payload["retrieved_at"]
    validate_chunk(request, chunk, frame)
    return frame


def validate_chunk(
    request: IngestRequest, chunk: RequestChunk, frame: pd.DataFrame
) -> None:
    """按类型验证主体、范围、唯一键、数值及必需字段。"""
    if frame.empty:
        if not request.allow_empty_chunks:
            raise ValueError(f"请求块 {chunk.key} 没有记录；允许空块需显式声明")
        return
    query = request.query
    if isinstance(query, MassiveSecurityMasterQuery):
        dates = frame["reference_date"]
        if not frame["active"].eq(True).all():
            raise ValueError("Massive 时点证券目录包含非活跃记录")
        if (
            not frame["market"].eq(query.market).all()
            or not frame["locale"].eq(query.locale).all()
        ):
            raise ValueError("Massive 时点证券目录市场或地区不匹配")
        if frame[["source_symbol", "name"]].isna().any().any():
            raise ValueError("Massive 时点证券目录缺少代码或名称")
        if frame["source_symbol"].duplicated().any():
            raise ValueError("Massive 时点证券目录代码重复")
        if (
            dates.isna().any()
            or not ((dates >= chunk.start) & (dates < chunk.end_exclusive)).all()
        ):
            raise ValueError("Massive 时点证券目录日期超出请求范围")
        return
    if isinstance(query, MassiveTickerDetailsQuery):
        row = frame.iloc[0]
        if len(frame) != 1 or row["source_symbol"] != chunk.subject:
            raise ValueError("Massive Ticker Overview 必须恰好返回请求代码")
        if row["reference_date"] != chunk.start:
            raise ValueError("Massive Ticker Overview 历史日期不一致")
        if row["market"] != query.market or row["locale"] != query.locale:
            raise ValueError("Massive Ticker Overview 市场或地区不一致")
        numeric = frame[
            [
                "market_cap",
                "share_class_shares_outstanding",
                "weighted_shares_outstanding",
            ]
        ].apply(pd.to_numeric, errors="coerce")
        present = numeric.notna()
        if (numeric.where(present) <= 0).any().any():
            raise ValueError("Massive Ticker Overview 市值或股本不是正数")
        return
    if isinstance(query, MassiveNewsQuery):
        start = pd.Timestamp(chunk.start, tz="UTC")
        end = pd.Timestamp(chunk.end_exclusive, tz="UTC")
        if (
            frame[["article_id", "source_symbol", "title"]].isna().any().any()
            or frame.duplicated(["article_id", "source_symbol"]).any()
            or not frame["source_symbol"].isin(query.symbols).all()
            or frame["published_at"].lt(start).any()
            or frame["published_at"].ge(end).any()
        ):
            raise ValueError("Massive 新闻标准表的身份、范围或唯一键非法")
        return
    elif isinstance(
        query, (MassiveBarsQuery, AlpacaBarsQuery, AlpacaWindowBarsQuery, IbkrBarsQuery)
    ):
        identity, dates, keys = "source_symbol", frame["session_date"], ["bar_start"]
        values = frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
        if (
            not np.isfinite(values).all()
            or (values[:, :4] <= 0).any()
            or (values[:, 4] < 0).any()
        ):
            raise ValueError("股票行情存在非法价格或成交量")
        if (frame["high"] < frame[["open", "low", "close"]].max(axis=1)).any() or (
            frame["low"] > frame[["open", "high", "close"]].min(axis=1)
        ).any():
            raise ValueError("股票行情 OHLC 关系非法")
        alignment = "min" if query.interval == "1m" else "h"
        if (
            query.interval != "1d"
            and (frame["bar_start"] != frame["bar_start"].dt.floor(alignment)).any()
        ):
            raise ValueError(f"日内开始时间未对齐 {query.interval}")
        if not frame["bar_start"].is_monotonic_increasing:
            raise ValueError("股票行情没有按时间递增")
        for name in ("vwap", "transactions"):
            optional = frame[name].dropna().to_numpy(dtype=float)
            if not np.isfinite(optional).all() or (optional < 0).any():
                raise ValueError(f"日内可选字段 {name} 存在非法数值")
            if name == "transactions" and (optional != np.floor(optional)).any():
                raise ValueError("成交笔数必须为整数")
    elif isinstance(query, OpenBBEquityQuery):
        identity, dates, keys = "symbol", frame["date"], ["date"]
    elif isinstance(query, FredHistoryQuery):
        from qrs.data.sources.us.fred.fred import validate_history_frame

        validate_history_frame(frame, chunk)
        identity, dates, keys = (
            "source_series_id",
            frame["date"],
            ["date", "realtime_start"],
        )
    elif isinstance(query, FredSeriesQuery):
        identity, dates, keys = "series_id", frame["date"], ["date"]
        if not np.isfinite(frame["value"].to_numpy(dtype=float)).all():
            raise ValueError("FRED 数值含未解释的缺失或非有限值")
    elif isinstance(query, SecFilingsQuery):
        identity, dates, keys = "cik", frame["filing_date"], ["accession_number"]
        if frame[["accession_number", "report_type", "report_url"]].isna().any().any():
            raise ValueError("SEC 披露缺少申报身份或文档链接")
        if not frame["report_type"].isin(query.form_types).all():
            raise ValueError("SEC 返回未请求的表单类型")
    else:
        raise ValueError("该查询类型必须使用专用来源校验")
    if not (frame[identity] == chunk.subject).all() or frame.duplicated(keys).any():
        raise ValueError("来源记录主体不一致或唯一键重复")
    if (
        dates.isna().any()
        or not ((dates >= chunk.start) & (dates < chunk.end_exclusive)).all()
    ):
        raise ValueError("来源返回记录超出请求半开区间")
