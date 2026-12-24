"""按明确的指数及日期需求补取中证价格指数，保留原件及未解释的估值字段。

现有 OpenBB Yahoo 桥接限定美股日线，无法保留中证原表和估值口径，
因此此处直接适配官方接口。历史发布时间未知时按本机取得时刻可知，仅供探索。
"""

import json
from datetime import UTC, date, datetime, timedelta

import pandas as pd

from qrs.data.pipelines.daily_collection import collect_daily
from qrs.data.pipelines.ingestion import retain_raw_response
from qrs.data.transport.transport_policy import build_http_session

from .definition import FEED_ID, SYMBOLS

URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"


def normalize_history(raw, symbol, start, end_exclusive, received_at):
    """核对日期、代码和价格，原始估值字段保留来源命名与未知定义。"""
    payload = json.loads(raw)
    if str(payload.get("code")) != "200" or not isinstance(payload.get("data"), list):
        raise ValueError("CSI_INVALID_RESPONSE：中证未返回有效日线表")
    frame = pd.DataFrame(payload["data"])
    required = {
        "tradeDate",
        "indexCode",
        "open",
        "high",
        "low",
        "close",
        "tradingVol",
        "tradingValue",
        "peg",
    }
    if frame.empty or not required <= set(frame):
        raise ValueError("CSI_INVALID_RESPONSE：中证日线为空或缺少字段")
    if not frame.indexCode.eq(SYMBOLS[symbol]).all():
        raise ValueError("CSI_IDENTITY_MISMATCH：返回指数代码与请求不符")
    days = pd.to_datetime(frame.tradeDate, format="%Y%m%d").dt.date
    if not (days.ge(start) & days.lt(end_exclusive)).all():
        raise ValueError("CSI_DATE_MISMATCH：返回日期超出请求窗口")
    result = pd.DataFrame(
        {
            "symbol": symbol,
            "timestamp": pd.to_datetime(
                frame.tradeDate, format="%Y%m%d"
            ).dt.tz_localize("Asia/Shanghai")
            + pd.Timedelta(hours=15),
            "available_at": received_at,
            "currency": "CNY",
            **{
                field: pd.to_numeric(frame[field], errors="raise")
                for field in ("open", "high", "low", "close")
            },
            "volume": pd.to_numeric(frame.tradingVol, errors="raise"),
            "source_trading_value": pd.to_numeric(frame.tradingValue, errors="raise"),
            "source_peg": pd.to_numeric(frame.peg, errors="raise"),
        }
    )
    return result


def collect_history(settings, symbols, start, end_exclusive):
    """使用已有日线协调器补缺；本地完整时不创建会话且零上游请求。"""
    if not set(symbols) <= set(SYMBOLS):
        raise ValueError("中证当前已核验范围为沪深300与中证500价格指数")

    def fetch(symbol, first, end):
        """一次明确请求保留起止、原件摘要与解析版本。"""
        params = dict(
            indexCode=SYMBOLS[symbol],
            startDate=first.strftime("%Y%m%d"),
            endDate=(end - timedelta(days=1)).strftime("%Y%m%d"),
        )
        began = datetime.now(UTC)
        with build_http_session("csi", settings) as session:
            with session.get(
                URL, params=params, headers={"Referer": "https://www.csindex.com.cn/"}
            ) as response:
                response.raise_for_status()
                raw = response.content
        received = datetime.now(UTC)
        evidence = retain_raw_response(
            settings,
            FEED_ID,
            raw,
            {
                "provider": "csi",
                "url": URL,
                "request": params,
                "collection_started_at": began.isoformat(),
                "retrieved_at": received.isoformat(),
                "parser_version": "csi-price-1",
                "historical_publication_time": "unknown",
                "units": {
                    "ohlc": "index_points",
                    "volume": "source_unverified",
                    "source_trading_value": "source_unverified",
                    "source_peg": "definition_unverified",
                },
            },
        )
        return normalize_history(raw, symbol, first, end, received), evidence

    return collect_daily(
        settings,
        FEED_ID,
        symbols,
        date.fromisoformat(start),
        date.fromisoformat(end_exclusive),
        fetch,
        eligibility="exploration",
    )
