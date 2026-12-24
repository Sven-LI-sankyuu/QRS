"""本机浏览查询。有限历史页与实时尾部分离，同源请求共用在途任务和短缓存。"""

import asyncio
import logging
from collections import OrderedDict
from time import monotonic, time
from typing import Literal

from pydantic import BaseModel

from qrs.data.pipelines.timing import measure_run
from qrs.data.sources import watch
from qrs.data.sources.crypto.binance.watch import events
from qrs.data.sources.watch_symbols import SECONDS, WatchBar, WatchSymbol
from qrs.data.transport.transport_policy import terminal_operation


class WatchPage(BaseModel):
    """历史截止和窗口固定，cursor 始终指向尚未请求的前一页。"""

    item: WatchSymbol
    interval: str
    start: int
    end: int
    since: int
    bars: list[WatchBar]
    missing: int
    trailing_gap: bool
    limited: bool
    status: Literal["open", "closed", "delayed"]


class WatchEvent(BaseModel):
    """流式消息同时用于接口合同与实际序列化。"""

    key: str
    interval: str
    bar: WatchBar | None
    state: Literal["sync", "tick", "interrupted"]


log = logging.getLogger("uvicorn.error")


class InvalidWindow(ValueError):
    """客户端指定的时间不在合法补页范围。"""


def window(item, interval, until, days, since=None):
    """默认补六千根连续柱或交易所近期范围，按原生周期限制分页。"""
    step = SECONDS[interval]
    now = int(time())
    if item.provider == "binance":
        offset = 259200 if interval == "1w" else 0
        boundary = ((now + offset) // step + 1) * step - offset
        end = until or boundary
        if (end + offset) % step or end > boundary:
            raise InvalidWindow
        count = (
            min(20000, max(1, days * 86400 // step))
            if days
            else (1827 if interval == "1d" else 520 if interval == "1w" else 6000)
        )
        left = max(0, boundary - count * step)
        if since is not None:
            if since < left - step * 2 or (since + offset) % step:
                raise InvalidWindow
            left = since
        return max(left, end - 600 * step), end, left, days * 86400 > 20000 * step
    midnight = now // 86400 * 86400
    depth = {"1m": 7, "5m": 59, "15m": 59, "1h": 729, "1d": 3653}[interval]
    size = {"1m": 2, "5m": 5, "15m": 14, "1h": 35, "1d": 600}[interval]
    if item.provider == "eastmoney" and interval != "1d":
        depth = min(depth, 30)
    end = until or now + 1
    if end > now + 1:
        raise InvalidWindow
    requested = days or (1827 if interval == "1d" else 30 if interval != "1m" else 7)
    left = midnight - (min(requested, depth) - 1) * 86400
    if since is not None:
        if since < left - 86400:
            raise InvalidWindow
        left = since
    return (
        max(left, ((end - 1) // 86400 - size + 1) * 86400),
        end,
        left,
        requested > depth,
    )


class Busy(Exception):
    """本机并发或缓存配额已满。"""


class Terminal:
    """每个 API 实例只使用自身工作区，报价和补页不能占用首批保留位置。"""

    def __init__(self, settings):
        """缓存、订阅表只由服务事件循环修改。"""
        self.settings = settings
        self.cache = OrderedDict()
        self.pending = {}
        self.streams = {}

    async def _call(self, key, ttl, fn, *args):
        """相同请求合并，慢调用不阻塞事件循环，也不无限排队。"""
        stamp = monotonic()
        if key in self.cache:
            expires, value = self.cache[key]
            if expires > stamp:
                log.info("terminal cache source=%s op=%s", *key[:2])
                self.cache.move_to_end(key)
                return value
            del self.cache[key]
        if key not in self.pending:
            if len(self.pending) >= (20 if key[1] == "first" else 16) or sum(
                k[:2] == key[:2] for k in self.pending
            ) >= (2 if key[1] == "quotes" else 4):
                raise Busy

            async def run():
                """只有实际执行者更新短缓存并释放在途名额。"""
                try:

                    def fetch():
                        """分别计量排队与真实读取，多个等待者共用一次发送。"""
                        start = monotonic()
                        token = terminal_operation.set(key[1])
                        outcome = "ok"
                        try:
                            with measure_run() as timing:
                                return fn(self.settings, *args)
                        except Exception as exc:
                            outcome = type(exc).__name__
                            raise
                        finally:
                            terminal_operation.reset(token)
                            log.info(
                                "terminal read source=%s op=%s result=%s "
                                "queue_ms=%.1f read_ms=%.1f parse_ms=%.1f",
                                *key[:2],
                                outcome,
                                (start - stamp) * 1000,
                                (monotonic() - start) * 1000,
                                timing["stage_ms"].get("parse", 0),
                            )

                    result = await asyncio.to_thread(fetch)
                    self.cache[key] = (monotonic() + ttl, result)
                    while len(self.cache) > 128:
                        self.cache.popitem(last=False)
                    return result
                finally:
                    self.pending.pop(key, None)

            self.pending[key] = asyncio.create_task(run())
            self.pending[key].add_done_callback(
                lambda t: None if t.cancelled() else t.exception()
            )
        else:
            log.info("terminal shared source=%s op=%s", *key[:2])
        value = await asyncio.shield(self.pending[key])
        log.info(
            "terminal return source=%s op=%s elapsed_ms=%.1f",
            *key[:2],
            (monotonic() - stamp) * 1000,
        )
        return value

    async def page(self, item, interval, until, days, repair=False, since=None):
        """补页复用已闭合历史。重连强制核对最近一页，禁用旧快照。"""
        start, end, left, limited = window(item, interval, until, days, since)
        if start >= end:
            raise InvalidWindow
        key = (
            item.provider,
            "history" if until else "first",
            item.key,
            interval,
            start,
            end if until or item.provider == "binance" else end // 10,
            repair,
        )
        bars, missing, trailing_gap = await self._call(
            key,
            0 if repair else 300 if until else 2,
            watch.history,
            item,
            interval,
            start,
            end,
        )
        if item.provider == "binance":
            status = "open" if item.basis == "trade" else "delayed"
        else:
            status = "delayed" if watch.is_open(item, time()) else "closed"
        return WatchPage(
            item=item,
            interval=interval,
            start=start,
            end=end,
            since=left,
            bars=bars,
            missing=missing,
            trailing_gap=trailing_gap,
            limited=limited,
            status=status,
        )

    def snapshots(self, keys):
        """在终端既有的有界缓存中选择最新已知报价，保留来源时间，不触发联网。"""
        latest = {}
        for key, (_, rows) in self.cache.items():
            if key[1] == "quotes":
                for row in rows:
                    if row.key in keys and (
                        row.key not in latest or row.at >= latest[row.key].at
                    ):
                        latest[row.key] = row
        return [latest[key] for key in keys if key in latest]

    async def quotes(self, items):
        """按源和产品批量缓存快照。"""
        key = (items[0].provider, "quotes", tuple(i.key for i in items))
        return await self._call(key, 10, watch.quotes, items)

    async def subscribe(self, item, interval):
        """一个上游连接服务多个同源标签页，慢读者溢出时要求重新核对。"""
        key = (item.key, interval)
        queue = asyncio.Queue(maxsize=8)
        if key not in self.streams:
            if len(self.streams) >= 12:
                raise Busy
            readers = set()
            self.streams[key] = (
                readers,
                asyncio.create_task(self._pump(item, interval, readers)),
            )
        readers, task = self.streams[key]
        readers.add(queue)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), 8)
                except TimeoutError:
                    yield ": keepalive\n\n"
                else:
                    yield f"data: {event.model_dump_json()}\n\n"
        finally:
            readers.discard(queue)
            if not readers:
                del self.streams[key]
                task.cancel()

    async def _pump(self, item, interval, readers):
        """有限退避重连，首条消息要求核对重叠区间。"""
        delay = 1

        def send(state, bar):
            """队列溢出显式要求发送快照，禁止悄悄跳过收盘。"""
            for queue in readers:
                sync = queue.full()
                if sync:
                    while not queue.empty():
                        queue.get_nowait()
                queue.put_nowait(
                    WatchEvent(
                        key=item.key,
                        interval=interval,
                        state="sync" if sync and bar else state,
                        bar=bar,
                    )
                )

        while True:
            try:
                first = True
                started = monotonic()
                async for bar in events(self.settings, item, interval):
                    if first:
                        log.info(
                            "terminal stream source=%s first_ms=%.1f",
                            item.provider,
                            (monotonic() - started) * 1000,
                        )
                    send("sync" if first else "tick", bar)
                    first = False
                    delay = 1
                log.info(
                    "terminal stream source=%s end=eof retry_s=%d", item.provider, delay
                )
                send("interrupted", None)
            except asyncio.CancelledError:
                log.info("terminal stream source=%s end=unsubscribe", item.provider)
                raise
            except Exception as exc:
                log.warning(
                    "terminal stream source=%s end=%s retry_s=%d",
                    item.provider,
                    type(exc).__name__,
                    delay,
                )
                send("interrupted", None)
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)
