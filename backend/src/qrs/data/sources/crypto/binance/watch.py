"""只读现货及 USDT 永续行情。推送只接受固定目标和成交 K 线。"""

import asyncio
import json
import time

import requests
from websockets.asyncio.client import connect

from qrs.data.sources.watch_symbols import (
    SECONDS,
    QuoteProtocolError,
    WatchBar,
    WatchQuote,
)
from qrs.data.transport.transport_policy import build_http_session

SPOT = "https://data-api.binance.vision/api/v3/"
FUTURES = "https://fapi.binance.com/fapi/v1/"


def history(get, item, interval, start, end):
    """保留上游半开边界，已结束的柱按发请求时刻判定，标记价没有成交量。"""
    spot = item.product == "spot"
    mark = item.basis == "mark"
    now = time.time()
    rows = get(
        (SPOT if spot else FUTURES) + ("markPriceKlines" if mark else "klines"),
        symbol=item.code,
        interval=interval,
        startTime=start * 1000,
        endTime=end * 1000 - 1,
        limit=1000,
    )
    received = time.time_ns() // 1000000
    bars = []
    if not isinstance(rows, list):
        raise QuoteProtocolError("fields")
    for row in rows:
        if (
            not isinstance(row, list)
            or len(row) != 12
            or row[6] + 1 - row[0] != SECONDS[interval] * 1000
            or row[0] % 1000
        ):
            raise QuoteProtocolError("K 线起止不符")
        opened = row[0] // 1000
        closed = (row[6] + 1) // 1000
        if (
            not start <= opened < end
            or (opened + (259200 if interval == "1w" else 0)) % SECONDS[interval]
        ):
            raise QuoteProtocolError("K 线不在请求网格内")
        bars.append(
            WatchBar(
                time=opened,
                end=closed,
                open=row[1],
                high=row[2],
                low=row[3],
                close=row[4],
                volume=None if mark else row[5],
                event=None,
                received=received,
                closed=closed <= now,
            )
        )
    return bars


def quotes(get, items):
    """现货批量取滚动报价，永续合约与标记价各自请求。"""
    if items[0].product == "spot":
        rows = get(
            SPOT + "ticker/24hr",
            symbols=json.dumps([i.code for i in items], separators=(",", ":")),
        )
    else:
        if len(items) != 1:
            raise ValueError
        item = items[0]
        rows = [
            get(
                FUTURES + ("premiumIndex" if item.basis == "mark" else "ticker/24hr"),
                symbol=item.code,
            )
        ]
    symbols = {i.code: i for i in items}
    result = []
    if not isinstance(rows, list):
        raise QuoteProtocolError("fields")
    for row in rows:
        if not isinstance(row, dict) or row.get("symbol") not in symbols:
            raise QuoteProtocolError("identity")
        item = symbols.pop(row["symbol"])
        if item.basis == "mark":
            result.append(
                WatchQuote(
                    key=item.key,
                    price=row["markPrice"],
                    previous=None,
                    basis="mark",
                    at=row["time"] // 1000,
                    low=None,
                    high=None,
                    status="delayed",
                )
            )
        else:
            result.append(
                WatchQuote(
                    key=item.key,
                    price=row["lastPrice"],
                    previous=row["openPrice"],
                    basis="24h",
                    at=row["closeTime"] // 1000,
                    low=row["lowPrice"],
                    high=row["highPrice"],
                    status="open",
                )
            )
    return result


def stream_bar(payload, item, interval):
    """核对来源事件、标的与周期，同柱数据为累计值。"""
    k = payload["k"]
    step = SECONDS[interval]
    if (
        payload["e"] != "kline"
        or payload["s"] != item.code
        or k["s"] != item.code
        or k["i"] != interval
        or type(k["x"]) is not bool
        or k["T"] + 1 - k["t"] != step * 1000
        or (k["t"] + (259200000 if interval == "1w" else 0)) % (step * 1000)
        or item.basis != "trade"
        or str(payload.get("st", 1)) != "1"
    ):
        raise ValueError("推送身份不一致")
    return WatchBar(
        time=k["t"] // 1000,
        end=(k["T"] + 1) // 1000,
        open=k["o"],
        high=k["h"],
        low=k["l"],
        close=k["c"],
        volume=k["v"],
        event=payload["E"],
        received=time.time_ns() // 1000000,
        closed=k["x"],
    )


class FixedConnection(connect):
    """拒绝握手重定向，避免重定向绕过单源域名与传输策略。"""

    def process_redirect(self, exc):
        """保持原异常，禁止自动跟随。"""
        return exc


def stream_route(settings, item, interval):
    """阻塞限流只在线程内执行，显式传递路由，禁用客户端自动发现代理。"""
    spot = item.product == "spot"
    host = "data-stream.binance.vision" if spot else "fstream.binance.com"
    with build_http_session("binance", settings) as session:
        policy = session.policy
        if (
            host not in policy.allowed_domains
            or item.basis != "trade"
            or item.provider != "binance"
            or interval not in item.intervals
        ):
            raise ValueError("推送来源不受支持")
        url = f"https://{host}"
        proxy = requests.utils.select_proxy(
            url,
            session.merge_environment_settings(url, {}, None, None, None)["proxies"],
        )
        session._take_token()
    path = "/ws/" if spot else "/market/ws/"
    return f"wss://{host}{path}{item.code.lower()}@kline_{interval}", proxy, policy


async def events(settings, item, interval):
    """只读一条流，超时交给订阅端标记中断并有限重连。"""
    url, proxy, policy = await asyncio.to_thread(stream_route, settings, item, interval)
    async with FixedConnection(
        url,
        proxy=proxy,
        open_timeout=min(10, policy.connect_timeout_s),
        close_timeout=2,
        max_size=16384,
        max_queue=8,
    ) as socket:
        while True:
            message = await asyncio.wait_for(
                socket.recv(), min(15, policy.read_timeout_s)
            )
            yield stream_bar(json.loads(message), item, interval)
