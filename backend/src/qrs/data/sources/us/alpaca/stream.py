"""提供 Alpaca 实时订阅与显式历史补齐。

市场事件与执行券商解耦。断线、权限不足和已发布分钟修订均交由运行时停单处理，
连接层不自动换源。交易所时间用于时效检查，本机接收时间仅用于传输诊断。
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import requests
from websockets.sync.client import connect

from qrs.data.instruments.market_data_contracts import (
    MarketDataConfig,
    MarketMinute,
    MarketQuote,
)
from qrs.data.instruments.subscription import InstrumentSubscription

__all__ = [
    "AlpacaMarketData",
    "MarketDataConfig",
    "MarketMinute",
    "MarketQuote",
    "alpaca_credentials",
    "open_stock_stream",
]


def stream_keys() -> tuple[str | None, str | None]:
    """只从本地环境获取密钥，错误和日志不包含密钥值。"""
    key = os.getenv("ALPACA_API_KEY") or os.getenv("APCA_API_KEY_ID")
    secret = (
        os.getenv("ALPACA_API_SECRET")
        or os.getenv("ALPACA_SECRET_KEY")
        or os.getenv("APCA_API_SECRET_KEY")
    )
    return key, secret


def alpaca_credentials() -> tuple[str, str]:
    """订阅和补齐都要求完整的进程凭据。"""
    key, secret = stream_keys()
    if not key or not secret:
        raise ValueError("缺少 Alpaca 行情凭据环境变量")
    return key, secret


def open_stock_stream(feed: str, key: str, secret: str, *, direct=False):
    """共用认证和行情地址。独立账户显式直连，订阅方按已授权的频道自行核对回执。"""
    if feed not in {"iex", "sip", "overnight"} or not key or not secret:
        raise ValueError("行情源或订阅凭据不完整")
    version = "v1beta1" if feed == "overnight" else "v2"
    stream = connect(
        f"wss://stream.data.alpaca.markets/{version}/{feed}",
        open_timeout=10 if direct else 15,
        **({"proxy": None, "close_timeout": 3} if direct else {}),
    )
    try:
        if json.loads(stream.recv(timeout=15)) != [
            {"T": "success", "msg": "connected"}
        ]:
            raise RuntimeError("Alpaca 连接握手失败")
        stream.send(json.dumps({"action": "auth", "key": key, "secret": secret}))
        response = json.loads(stream.recv(timeout=15))
        if response != [{"T": "success", "msg": "authenticated"}]:
            raise PermissionError(
                f"Alpaca 认证失败，错误码 {[row.get('code') for row in response]}"
            )
        return stream
    except BaseException:
        stream.close()
        raise


class AlpacaMarketData:
    """使用一个 WebSocket 连接管理动态报价、分钟线和修订流。"""

    def __init__(
        self,
        config: MarketDataConfig,
        output: queue.Queue[tuple[str, Any]],
        *,
        direct=False,
        quotes_only=False,
    ) -> None:
        """建立显式来源和有界事件队列，不发起网络请求。"""
        if config.provider != "alpaca":
            raise ValueError("Alpaca 适配器要求 alpaca 来源")
        self.config = config
        self.output = output
        self.direct = direct
        self.channels = (
            ("quotes",) if quotes_only else ("quotes", "bars", "updatedBars")
        )
        self.timestamps = {}
        self.instruments: dict[str, InstrumentSubscription] = {}
        self.socket: Any = None
        self.thread: threading.Thread | None = None
        self.stopped = threading.Event()
        self.subscription: dict[str, Any] = {}
        self.failure: str | None = None
        self.received_ns: int | None = None

    def _emit(self, kind: str, value: Any) -> None:
        """以有界等待传递事件，积压必须表现为故障。"""
        self.output.put((kind, value), timeout=5)

    def start(
        self,
        instruments: list[InstrumentSubscription],
        *,
        keys: tuple[str, str] | None = None,
    ) -> None:
        """完成连接与认证后启动接收线程，再请求订阅。"""
        self.socket = open_stock_stream(
            self.config.feed, *(keys or alpaca_credentials()), direct=self.direct
        )
        self.update_subscriptions(instruments)
        self.thread = threading.Thread(
            target=self._receive, name="alpaca-market", daemon=True
        )
        self.thread.start()
        self.wait_for_subscription()

    def update_subscriptions(self, instruments: list[InstrumentSubscription]) -> None:
        """原子核对订阅容量后发送增删，券商持仓集合由运行时合入。"""
        wanted = {row.symbol: row for row in instruments}
        if len(wanted) != len(instruments) or len(wanted) > self.config.max_symbols:
            raise ValueError("行情标的身份重复或超过冻结订阅容量")
        previous = set(self.instruments)
        self.instruments = wanted
        for action, symbols in (
            ("unsubscribe", previous - wanted.keys()),
            ("subscribe", wanted.keys() - previous),
        ):
            if symbols:
                self.socket.send(
                    json.dumps(
                        {
                            "action": action,
                            **{channel: sorted(symbols) for channel in self.channels},
                        }
                    )
                )
        if self.thread is not None:
            self.wait_for_subscription()

    def wait_for_subscription(self, timeout: float = 15) -> None:
        """请求的所有频道确认后，运行器才可使用新集合。"""
        expected = set(self.instruments)
        deadline = time.monotonic() + timeout
        while any(
            set(self.subscription.get(key, [])) != expected for key in self.channels
        ):
            if self.failure is not None:
                raise RuntimeError(self.failure)
            if time.monotonic() >= deadline:
                raise TimeoutError("实时订阅尚未全部确认，保持停止新订单")
            time.sleep(0.05)

    def _bar(self, raw: dict[str, Any], received: datetime) -> MarketMinute:
        """将历史或流式 Bar 转为统一合同。"""
        started = datetime.fromisoformat(raw["t"].replace("Z", "+00:00"))
        return MarketMinute(
            instrument_id=self.instruments[raw["S"]].instrument_id,
            started_at=started,
            ended_at=started + timedelta(minutes=1),
            received_at=received,
            open=raw["o"],
            high=raw["h"],
            low=raw["l"],
            close=raw["c"],
            volume=raw["v"],
            turnover=raw["v"] * raw["vw"],
            transactions=raw["n"],
            provider="alpaca",
            feed=self.config.feed,
            coverage=self.config.coverage,
            revision=raw.get("T") == "u",
        )

    def _quote(self, raw, received):
        """原始手数只证明该侧有量。纳秒顺序按交易所时刻核对，撤价也保留时序。"""
        symbol = raw["S"]
        ident = self.instruments[symbol].instrument_id
        try:
            stamp = raw.get("t")
            match = isinstance(stamp, str) and re.fullmatch(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.(\d{1,9}))?(?:Z|[+-]\d\d:\d\d)",
                stamp,
            )
            if not match:
                raise ValueError("timestamp")
            at = datetime.fromisoformat(stamp)
            order = (at, (match[1] or "").ljust(9, "0"))
            if at > received or order < self.timestamps.get(symbol, order):
                raise ValueError("sequence")
            self.timestamps[symbol] = order
            if (
                any(
                    type(raw.get(k)) not in {int, float} or not math.isfinite(raw[k])
                    for k in ("bp", "ap")
                )
                or not 0 < raw["bp"] <= raw["ap"]
                or any(type(raw.get(k)) is not int or raw[k] <= 0 for k in ("bs", "as"))
            ):
                raise ValueError("price_or_size")
            quote = MarketQuote(
                instrument_id=ident,
                bid=raw["bp"],
                ask=raw["ap"],
                bid_lots=raw["bs"],
                ask_lots=raw["as"],
                market_at=at,
                exchange_stamp=stamp,
                received_at=received,
                provider="alpaca",
                feed=self.config.feed,
                coverage=self.config.coverage,
            )
        except (ValueError, OverflowError) as exc:
            self._emit(
                "market_invalid_quote",
                dict(
                    symbol=symbol,
                    instrument_id=ident,
                    at=received.isoformat(),
                    reason=str(exc)[:100],
                    raw={k: str(raw.get(k)) for k in ("t", "bp", "ap", "bs", "as")},
                ),
            )
        else:
            self._emit("quote", quote)

    def _receive(self) -> None:
        """持续接收并显式传播服务错误与连接中断。"""
        try:
            while not self.stopped.is_set():
                try:
                    message = self.socket.recv(timeout=1)
                except TimeoutError:
                    continue
                self.received_ns = time.monotonic_ns()
                for raw in json.loads(message):
                    kind = raw["T"]
                    received = datetime.now(UTC)
                    if kind == "error":
                        raise RuntimeError(f"Alpaca 行情错误 code={raw.get('code')}")
                    if kind == "subscription":
                        if self.channels == ("quotes",) and any(
                            value
                            for key, value in raw.items()
                            if key not in {"T", "quotes"}
                        ):
                            raise PermissionError("双边专用连接出现其他订阅")
                        self.subscription = raw
                        self._emit("market_subscription", raw)
                    elif kind == "q" and raw["S"] in self.instruments:
                        self._quote(raw, received)
                    elif kind in {"b", "u"} and raw["S"] in self.instruments:
                        self._emit("bar", self._bar(raw, received))
        except Exception as exc:
            if not self.stopped.is_set():
                self.failure = f"{type(exc).__name__}: {exc}"
                self._emit(
                    "market_failure",
                    {"error_type": type(exc).__name__, "message": str(exc)},
                )

    def history(
        self, symbols: list[str], start: datetime, end: datetime
    ) -> list[MarketMinute]:
        """分页读取指定来源的原始分钟；用于预热和停单后的显式补齐。"""
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("历史区间必须是递增的带时区时刻")
        key, secret = alpaca_credentials()
        params: dict[str, Any] = {
            "symbols": ",".join(symbols),
            "timeframe": "1Min",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "feed": self.config.feed,
            "adjustment": "raw",
            "limit": 10000,
        }
        result: list[MarketMinute] = []
        seen_tokens: set[str] = set()
        while True:
            response = requests.get(
                "https://data.alpaca.markets/v2/stocks/bars",
                params=params,
                headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
                timeout=30,
            )
            if response.status_code != 200:
                raise RuntimeError(f"Alpaca 历史行情失败 HTTP {response.status_code}")
            body = response.json()
            for symbol, rows in body["bars"].items():
                result.extend(
                    self._bar({**row, "S": symbol}, datetime.now(UTC)) for row in rows
                )
            token = body.get("next_page_token")
            if not token:
                break
            if token in seen_tokens:
                raise RuntimeError("Alpaca 历史分页令牌重复")
            seen_tokens.add(token)
            params["page_token"] = token
        return sorted(
            (row for row in result if start <= row.started_at and row.ended_at <= end),
            key=lambda row: (row.started_at, row.instrument_id),
        )

    def close(self) -> None:
        """关闭数据源并确认接收线程退出。"""
        self.stopped.set()
        if self.socket is not None:
            self.socket.close()
        if self.thread is not None:
            self.thread.join(6)
            if self.thread.is_alive():
                raise RuntimeError("Alpaca 接收线程未退出")
