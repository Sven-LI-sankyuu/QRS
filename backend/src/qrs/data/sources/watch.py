"""短期看盘适配，复用正式传输和协议。返回原生周期，不写研究文件。"""

import time
from datetime import datetime, timedelta
from functools import lru_cache, wraps
from json import JSONDecodeError
from urllib.parse import quote
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
from pydantic import ValidationError

from qrs.data.pipelines.timing import stage
from qrs.data.sources.crypto.binance import watch as binance
from qrs.data.sources.multi import eastmoney
from qrs.data.sources.multi.yahoo.daily import API_TEMPLATES, USER_AGENT
from qrs.data.sources.watch_symbols import (
    SECONDS,
    QuoteProtocolError,
    WatchBar,
    WatchQuote,
)
from qrs.data.transport.transport_policy import build_http_session


@lru_cache(maxsize=12)
def sessions(calendar):
    """按真实交易会话分段，午间休市和节假日不作为缺柱。"""
    schedule = xcals.get_calendar(calendar).schedule
    result = {}
    for day, left, pause, resume, right in schedule.itertuples(name=None):
        start, end = int(left.timestamp()), int(right.timestamp())
        if pause is not None and pause == pause:
            result[day.date()] = [
                (start, int(pause.timestamp())),
                (int(resume.timestamp()), end),
            ]
        else:
            result[day.date()] = [(start, end)]
    return result


def is_open(item, now):
    """使用交易所当地日期及休市边界判断开市状态。"""
    day = datetime.fromtimestamp(now, ZoneInfo(item.timezone)).date()
    return any(
        a <= now < b
        for offset in (-1, 0, 1)
        for a, b in sessions(item.calendar).get(day + timedelta(days=offset), [])
    )


def slots(item, interval, start, end):
    """构造半开网格，收市前的末段可短于一个周期。"""
    zone = ZoneInfo(item.timezone)
    first = datetime.fromtimestamp(start, zone).date() - timedelta(days=1)
    last = datetime.fromtimestamp(end, zone).date() + timedelta(days=1)
    schedule = sessions(item.calendar)
    result = {}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        parts = schedule.get(day)
        if not parts:
            continue
        if interval == "1d":
            result[day] = (parts[0][0], parts[-1][1])
        else:
            step = SECONDS[interval]
            for a, b in parts:
                for t in range(a, b, step):
                    right = min(t + step, b)
                    result[right if item.provider == "eastmoney" else t] = (t, right)
    return result


def _yahoo(get, item, **params):
    """核对代码、报价品种和币种，拒绝同名跨市场结果。"""
    payload = get(API_TEMPLATES[0].format(symbol=quote(item.code, safe="")), **params)
    chart = payload["chart"]
    if (
        chart["error"]
        or not isinstance(chart["result"], list)
        or len(chart["result"]) != 1
    ):
        raise QuoteProtocolError
    result = chart["result"][0]
    meta = result["meta"]
    expected = {
        "equity": "EQUITY",
        "etf": "ETF",
        "index": "INDEX",
        "yield": "INDEX",
        "fx": "CURRENCY",
        "continuous_future": "FUTURE",
    }
    if (
        meta["symbol"] != item.code
        or meta["instrumentType"] != expected[item.product]
        or item.currency != "%"
        and meta.get("currency") != item.currency
    ):
        raise QuoteProtocolError("行情身份不符")
    return result


def secid(item):
    """东方财富港股代码补足五位，沪深前缀来自明确市场。"""
    prefix, code = item.key.split(":")
    if prefix == "hk":
        return "116." + code.split(".")[0].zfill(5)
    return ("1." if prefix == "sh" else "0.") + code


def _rows(session, get, item, interval, start, end, zone):
    """Yahoo 采用开盘时间，东方财富分钟线采用结束时间，缺少成交量时保持空。"""
    if item.provider == "eastmoney":
        response = eastmoney.request_klines(
            session,
            secid(item),
            {"5m": 5, "15m": 15, "1h": 60, "1d": 101}[interval],
            0,
            datetime.fromtimestamp(start, zone).date(),
            datetime.fromtimestamp(end - 1, zone).date() + timedelta(days=1),
            max_attempts=1,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": "https://quote.eastmoney.com/",
            },
        )
        response.raise_for_status()
        try:
            with stage("parse"):
                records = eastmoney.kline_rows(response.json(), secid(item))
        except ValueError as exc:
            raise QuoteProtocolError("identity") from exc
        for row in records:
            dt = datetime.fromisoformat(row[0]).replace(tzinfo=zone)
            yield dt, row[1], row[3], row[4], row[2], row[5] if row[5] != "-" else None
    else:
        result = _yahoo(
            get,
            item,
            interval=interval,
            period1=start,
            period2=end,
            includePrePost="false",
        )
        if not result.get("timestamp"):
            return
        meta = result["meta"]
        if meta["dataGranularity"] not in (
            {"60m", "1h"} if interval == "1h" else {interval}
        ):
            raise QuoteProtocolError
        values = result["indicators"]["quote"][0]
        for i, t in enumerate(result["timestamp"]):
            if interval != "1d" and t % 60:
                if i == len(result["timestamp"]) - 1 and t == meta.get(
                    "regularMarketTime"
                ):
                    continue
                raise QuoteProtocolError("上游分钟时间不对齐")
            dt = datetime.fromtimestamp(t, zone)
            ohlc = [values[key][i] for key in ("open", "high", "low", "close")]
            if None in ohlc:
                continue
            vol = values["volume"][i] if values.get("volume") else None
            if item.product in {"yield", "fx", "index"} and not vol:
                vol = None
            yield dt, *ohlc, vol


def _get(session):
    """每页只占一次实际发送预算，响应正文不进入页面异常。"""

    def request(url, **params):
        """读取供应商 JSON，拒绝错误状态。"""
        response = session.get(
            url, params=params, headers={"User-Agent": USER_AGENT}, max_attempts=1
        )
        response.raise_for_status()
        with stage("parse"):
            value = response.json()
        if not isinstance(value, (dict, list)):
            raise QuoteProtocolError("fields")
        return value

    return request


def _protocol(parse):
    """将来源解码缺项和模型校验失败留在适配器，不在接口猜测异常来源。"""

    @wraps(parse)
    def validate(*args, **kwargs):
        """保留传输异常类型，禁止把原始响应发送至浏览器。"""
        try:
            return parse(*args, **kwargs)
        except (KeyError, IndexError, ValidationError, JSONDecodeError) as exc:
            raise QuoteProtocolError("fields") from exc

    return validate


@_protocol
def history(settings, item, interval, start, end):
    """按唯一开盘时刻组织一页行情，严格区分无交易会话和缺失。"""
    now = time.time()
    with build_http_session(item.provider, settings) as session:
        get = _get(session)
        if item.provider == "binance":
            bars = binance.history(get, item, interval, start, end)
            expected = range(start, end, SECONDS[interval])
        else:
            zone = ZoneInfo(item.timezone)
            grid = slots(item, interval, start, end)
            expected = [a for a, b in grid.values() if start <= a < end and a <= now]
            bars = []
            if expected:
                rows = _rows(session, get, item, interval, start, end, zone)
                for dt, o, h, low, c, volume in rows:
                    t = int(dt.timestamp())
                    key = dt.date() if interval == "1d" else t
                    if key not in grid:
                        raise QuoteProtocolError("上游会话或周期不一致")
                    a, b = grid[key]
                    if start <= a < end and a <= now:
                        bars.append(
                            WatchBar(
                                time=a,
                                end=b,
                                open=o,
                                high=h,
                                low=low,
                                close=c,
                                volume=volume,
                                closed=b <= now,
                                event=None,
                                received=time.time_ns() // 1000000,
                            )
                        )
    if [bar.time for bar in bars] != sorted({bar.time for bar in bars}):
        raise QuoteProtocolError("重复或乱序")
    missing = set(expected).difference(b.time for b in bars)
    previous = {b: a for a, b in zip(expected, expected[1:], strict=False)}
    return (
        [
            b.model_copy(update={"gap": True}) if previous.get(b.time) in missing else b
            for b in bars
        ],
        len(missing),
        bool(expected and expected[-1] in missing),
    )


@_protocol
def quotes(settings, items):
    """同一来源的自选快照；未返回的行单独标记，不补价格。"""
    item = items[0]
    with build_http_session(item.provider, settings) as session:
        get = _get(session)
        if item.provider == "binance":
            return binance.quotes(get, items)
        now = time.time()
        if item.provider == "eastmoney":
            ids = {secid(i): i for i in items}
            payload = get(
                "https://push2.eastmoney.com/api/qt/ulist.np/get",
                secids=",".join(ids),
                fields="f2,f12,f13,f15,f16,f18,f124",
                fltt=2,
            )
            result = []
            if (
                not isinstance(payload, dict)
                or not isinstance(payload.get("data"), dict)
                or not isinstance(payload["data"].get("diff"), list)
            ):
                raise QuoteProtocolError("fields")
            seen = set()
            for row in payload["data"]["diff"]:
                i = ids[f"{row['f13']}.{row['f12']}"]
                if i.key in seen:
                    raise QuoteProtocolError("identity")
                seen.add(i.key)
                if row["f2"] == "-":
                    continue
                result.append(
                    WatchQuote(
                        key=i.key,
                        price=row["f2"],
                        previous=row["f18"] if row["f18"] != "-" else None,
                        at=row["f124"],
                        basis="previous",
                        high=row["f15"] if row["f15"] != "-" else None,
                        low=row["f16"] if row["f16"] != "-" else None,
                        status="delayed" if is_open(i, now) else "closed",
                    )
                )
            return result
        if len(items) != 1:
            raise QuoteProtocolError
        meta = _yahoo(get, item, interval="1d", range="1d")["meta"]
        return [
            WatchQuote(
                key=item.key,
                price=meta["regularMarketPrice"],
                previous=meta.get("chartPreviousClose"),
                at=meta["regularMarketTime"],
                basis="previous",
                low=meta.get("regularMarketDayLow"),
                high=meta.get("regularMarketDayHigh"),
                status="delayed" if is_open(item, now) else "closed",
            )
        ]
