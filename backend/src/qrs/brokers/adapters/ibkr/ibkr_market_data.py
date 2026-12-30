"""把 IBKR 实时报价与五秒聚合分钟接入和 Alpaca 相同的市场事件合同。

报价回调没有交易所时间，明确使用本机接收时间语义；延迟和冻结类型一律失败。
订阅集合变化保留同一账户连接；断档历史按原请求和完成回调归档后恢复。
"""

from __future__ import annotations

import queue
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from math import isfinite
from threading import RLock
from typing import Any
from uuid import uuid4

from qrs.data.instruments.market_data_contracts import (
    MarketDataConfig,
    MarketMinute,
    MarketQuote,
)
from qrs.data.instruments.subscription import InstrumentSubscription, QuoteInstrument
from qrs.data.quality.stream import StreamHealth

from .ibkr_minute_bars import IbkrFiveSecondBar, IbkrMinuteBarAggregator
from .ibkr_session import HistoricalRequestError, MarketLinesBusy, MarketQuotaWait


class IbkrMarketData:
    """为共用运行器提供 IBKR 行情实现。"""

    def __init__(
        self,
        api: Any,
        contracts: dict[int, Any],
        config: MarketDataConfig,
        output: queue.Queue[tuple[str, Any]],
        *,
        bind_callbacks: bool = True,
    ) -> None:
        """绑定现有会话、合约与明确实时权限要求。"""
        self.api, self.contracts, self.config, self.output = (
            api,
            contracts,
            config,
            output,
        )
        self.requests: dict[int, QuoteInstrument] = {}
        self.request_kinds: dict[int, str] = {}
        self.bar_progress: dict[int, dict[str, Any]] = {}
        self.cancelled_requests: deque[int] = deque(maxlen=512)
        self._lock = getattr(api, "condition", RLock())
        self.health: dict[int, StreamHealth] = {}
        self.age_limits: dict[str, timedelta] = {}
        self._retry: dict[tuple[str, str], tuple[int, float]] = {}
        self._last_change = 0.0
        self._renewed_silent = False
        self._sent = {}
        self.connection_id = uuid4().hex
        self._quote_seq = {}
        self._protection_refresh: set[int] = set()
        self._reserved_bar = None
        self._quota_due = {}
        self._pending_retry = {}
        self._conflicts = {}
        self._next_review = 0.0
        self._seen_reviews: set[str] = set()
        self._suspended: set[tuple[str, str]] = set()
        self.next_change = None
        self._failed = False
        self._disconnected = False
        self.aggregator = IbkrMinuteBarAggregator(self._slice_revision)
        self.instruments: dict[str, InstrumentSubscription] = {}
        self.emitted_minute: dict[int, datetime] = {}
        self.split_events: list[dict[str, Any]] = []
        self.history_progress = None
        if bind_callbacks:
            self.api.market_provider = self

    def start(self, instruments: list[InstrumentSubscription]) -> None:
        """开始请求类型为实时的报价和五秒 Bar。"""
        self.update_subscriptions(instruments)

    def _slice_revision(
        self, previous: IbkrFiveSecondBar, current: IbkrFiveSecondBar
    ) -> None:
        """先保留修订前后原文；是否仍可影响决策由运行器的发布时限决定。"""
        self.output.put(
            (
                "market_slice_revision",
                {
                    "previous": previous.model_dump(mode="json"),
                    "current": current.model_dump(mode="json"),
                    "received_at": datetime.now(UTC).isoformat(),
                },
            ),
            block=False,
        )

    def history(
        self, symbols: list[str], start: datetime, end: datetime
    ) -> list[MarketMinute]:
        """读取同源历史并按明确拆股事实还原历史原始价格，完成范围留在日志。"""
        if start.tzinfo is None or end.tzinfo is None or not start < end:
            raise ValueError("历史时间边界无效")
        result = []
        for symbol in symbols:
            instrument = self.instruments[symbol]
            cursor = start
            while cursor < end:
                stop = min(end, cursor + timedelta(days=7))
                evidence = self._history_window(instrument, cursor, stop)
                self.output.put(("market_history_response", evidence), block=False)
                result.extend(self._history_minutes(instrument, cursor, stop, evidence))
                cursor = stop
                if self.history_progress is not None:
                    self.history_progress()
        return sorted(result, key=lambda row: (row.started_at, row.instrument_id))

    def wake_account(self, reason):
        """明确传递账户事实的失效类别。"""
        self.wake(account=True, reason=reason)

    def wake(self, *, account=False, reason="unknown"):
        """只通知支持事件唤醒的部署输入。"""
        notify = getattr(self.output, "wake", None)
        if notify:
            if account and callable(getattr(type(self.output), "account_state", None)):
                notify(account=True, reason=reason)
            else:
                notify(account=account)

    def begin_history(self, symbol, start, end):
        """只允许已订阅的分钟合约提交已结束缺口。"""
        row = self.instruments[symbol]
        return self.api.begin_history(self.contracts[row.con_id], start, end)

    def poll_history(self, request, symbol, start, end):
        """核验回执身份与区间，撤订后的晚到结果仅留作证据。"""
        try:
            evidence = self.api.poll_history(request)
        except (TimeoutError, HistoricalRequestError) as error:
            self.output.put_nowait(
                (
                    "market_history_query_failed",
                    dict(
                        request=request,
                        symbol=symbol,
                        start=start.isoformat(),
                        end=end.isoformat(),
                        reason=type(error).__name__,
                        codes=[row["code"] for row in getattr(error, "errors", ())],
                    ),
                )
            )
            return []
        if evidence is None:
            return None
        self.output.put_nowait(("market_history_response", evidence))
        instrument = self.instruments.get(symbol)
        if instrument is None:
            return []
        if (
            evidence["request"] != request
            or evidence["con_id"] != instrument.con_id
            or evidence["start"] != start.isoformat()
            or evidence["end"] != end.isoformat()
            or evidence["completion"] is None
            or evidence["what_to_show"] != "TRADES"
            or evidence["price_semantics"] != "ibkr_trades_split_adjusted"
        ):
            raise ValueError("同源历史回执身份、完成屏障或价格口径不符")
        return self._history_minutes(instrument, start, end, evidence)

    def _history_minutes(self, instrument, cursor, stop, evidence):
        """按同一价格与交易量口径转换原始回执。"""
        symbol = instrument.symbol
        result = []
        received = datetime.fromisoformat(evidence["received_at"])
        seen = set()
        for raw in evidence["bars"]:
            begun = datetime.fromtimestamp(int(raw["date"]), UTC)
            ended = begun + timedelta(minutes=1)
            if begun < cursor or ended > stop:
                continue
            if begun in seen:
                raise ValueError("IBKR 历史响应存在重复分钟")
            seen.add(begun)
            ratio = 1.0
            for action in self.split_events:
                effective = datetime.fromisoformat(
                    str(action["effective_at"]).replace("Z", "+00:00")
                )
                if action["source_symbol"] == symbol and begun < effective <= received:
                    ratio *= float(action["new_shares"]) / float(action["old_shares"])
            volume = float(raw["volume"]) / ratio
            wap = float(raw["wap"]) * ratio
            result.append(
                MarketMinute(
                    instrument_id=instrument.instrument_id,
                    started_at=begun,
                    ended_at=ended,
                    received_at=received,
                    open=raw["open"] * ratio,
                    high=raw["high"] * ratio,
                    low=raw["low"] * ratio,
                    close=raw["close"] * ratio,
                    volume=volume,
                    turnover=volume * wap * instrument.multiplier,
                    transactions=raw["bar_count"],
                    provider="ibkr",
                    feed="realtime",
                    coverage=self.config.coverage,
                )
            )
        return sorted(result, key=lambda row: row.started_at)

    def _history_window(
        self, instrument: InstrumentSubscription, start: datetime, end: datetime
    ) -> dict[str, Any]:
        """短窗口无数据时用同合约较宽查询取得正式结束回报，保留两次事实。"""
        contract = self.contracts[instrument.con_id]
        try:
            return self.api.historical_bars(
                contract, start, end, progress=self.history_progress
            )
        except HistoricalRequestError as exc:
            expected = (
                "Historical Market Data Service error message:"
                f"HMDS query returned no data: {contract.symbol}"
                f"@{contract.exchange} Trades"
            )
            if (
                end - start >= timedelta(days=1)
                or not exc.errors
                or getattr(exc, "__notes__", None)
                or any(
                    row["code"] != 162 or row["message"] != expected
                    for row in exc.errors
                )
            ):
                raise
            failure = {
                "request": exc.request,
                "symbol": instrument.symbol,
                "con_id": instrument.con_id,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "errors": exc.errors,
                "received_at": datetime.now(UTC).isoformat(),
            }
            self.output.put(("market_history_query_failed", failure), block=False)
            evidence = self.api.historical_bars(
                contract, end - timedelta(days=1), end, progress=self.history_progress
            )
            if evidence.get("completion") is None or not evidence.get("bars"):
                raise RuntimeError(
                    "扩大历史查询仍无已完成的有效行情，不能确认原窗口"
                ) from exc
            evidence["requested_window"] = {
                "start": start.isoformat(),
                "end": end.isoformat(),
            }
            evidence["prior_empty_query"] = failure
            return evidence

    def update_subscriptions(
        self,
        instruments: list[InstrumentSubscription],
        *,
        quotes: list[QuoteInstrument] | None = None,
    ) -> None:
        """分别同步成交线和报价线。省略报价名单时沿用每只两条线的配对模式。"""
        bars, wanted, existing = self._validated(instruments, quotes)
        with self._lock:
            now = time.monotonic()
            # 撤订后也保留短期退避，避免同一拒权标的反复进入名单打满网关。
            self._retry = {
                k: v
                for k, v in self._retry.items()
                if k in existing or v[1] + 300 > now
            }
            blocked = self._suspended | {
                k for k, (_, due) in self._retry.items() if due > now
            }
            quote_limit = self.age_limits.get("quote")
            quote_refresh_at = (
                datetime.now(UTC) - quote_limit / 2 if quote_limit is not None else None
            )
            retry = {
                k
                for k, req in existing.items()
                if k in wanted
                and k not in blocked
                and (
                    self.health[req].state == "unavailable"
                    or (
                        k[1] == "quote"
                        and self.health[req].state in {"live", "stale"}
                        and quote_refresh_at is not None
                        and self.health[req].last_valid_at is not None
                        and self.health[req].last_valid_at <= quote_refresh_at
                    )
                )
            }
            retry_health = {k: self.health[existing[k]] for k in retry}
        added = (wanted.keys() - existing - blocked) | retry
        removed = (existing.keys() - wanted) | retry
        total = len(existing) - len(removed) + len(added)
        if not (added or removed):
            return
        if not self.api.client.isConnected():
            raise ConnectionError("IBKR 行情连接已断开")
        peak = max(len(existing), total)
        self.api.reserve_market_subscriptions(
            sum(kind == "five_second_bar" for _, kind in added), total=peak
        )
        try:
            for key in sorted(removed):
                self._pace(quotes is not None)
                self._remove(existing[key])
            for identity, kind in sorted(added, key=lambda k: (k[0], k[1] != "quote")):
                self._pace(quotes is not None)
                key = identity, kind
                self._add(key, wanted[key], retry_health.get(key))
            if not self.api.client.isConnected():
                raise ConnectionError("IBKR 行情变更中连接中断")
            if total < peak:
                self.api.reserve_market_subscriptions(0, total=total)
            self.instruments = bars
            self.output.put(
                (
                    "market_subscription",
                    {
                        "provider": "ibkr",
                        "feed": "realtime",
                        "symbols": sorted(bars),
                        "requests": self.subscription_diagnostics(),
                    },
                ),
                block=False,
            )
        except BaseException:
            self._failed = True
            raise

    def _validated(self, instruments, quotes):
        """按合约、流和标的核对完整目标，验证通过后才能拆旧请求。"""
        if self._disconnected:
            raise ConnectionError("IBKR 行情连接已断开")
        if self._failed:
            raise RuntimeError("行情变更中断，须关闭连接后重建订阅")
        quote_rows = instruments if quotes is None else quotes
        bars = {row.symbol: row for row in instruments}
        if len(bars) != len(instruments) or len(bars) > self.config.max_symbols:
            raise ValueError("连续分钟集合重复或超过配置容量")
        wanted = {
            (row.instrument_id, kind): row
            for kind, rows in (("quote", quote_rows), ("five_second_bar", instruments))
            for row in rows
        }
        if len(wanted) != len(instruments) + len(quote_rows):
            raise ValueError("同类行情请求有重复标的")
        identities = {}
        for row in (*self.requests.values(), *wanted.values()):
            identities.setdefault(row.instrument_id, (row.con_id, row.symbol))
            if identities[row.instrument_id] != (row.con_id, row.symbol):
                raise ValueError("同一标的的合约身份不一致")
            if row.con_id not in self.contracts:
                raise ValueError(f"合约未经解析 {row.instrument_id}")
        if len({v[0] for v in identities.values()}) != len(identities) or len(
            {v[1] for v in identities.values()}
        ) != len(identities):
            raise ValueError("合约和订阅别名必须唯一对应")
        existing = {
            (row.instrument_id, self.request_kinds[req]): req
            for req, row in self.requests.items()
        }
        for row in instruments:
            previous = self.instruments.get(row.symbol)
            if previous is not None and previous != row:
                raise ValueError("连续分钟标的的合约定义发生变化")
        if (
            self.config.quote_rotation
            and len(quote_rows) > self.config.quote_rotation.slots
        ):
            raise ValueError("双边报价超过冻结容量")
        return bars, wanted, existing

    def _add(self, key, row, prior):
        """在锁内登记新代次，网络调用不持有回调锁。"""
        kind = key[1]
        contract = self.contracts[row.con_id]
        with self._lock:
            self.api.request_sequence += 1
            request = self.api.request_sequence
            stamp = datetime.now(UTC)
            self._sent[request] = stamp
            self.health[request] = StreamHealth(
                stamp,
                incidents=prior.incidents if prior else 0,
                outage_since=prior.outage_since if prior else None,
            )
            self.requests[request] = row
            self.request_kinds[request] = kind
            if kind == "five_second_bar":
                self.bar_progress[request] = {"callbacks": 0, "complete_minutes": 0}
        if kind == "quote":
            self.api.subscribe(request, contract, 1)
        else:
            self.api.client.reqRealTimeBars(request, contract, 5, "TRADES", False, [])
        return request

    def prioritize_protection_quote(self, symbol, max_age):
        """只标记确有双边且已超龄的本代请求。换订仍由原调度器按额度执行。"""
        with self._lock:
            now = datetime.now(UTC)
            for request, row in self.requests.items():
                if (
                    row.symbol != symbol
                    or self.request_kinds[request] != "quote"
                    or not self._quote_seq.get(request)
                ):
                    continue
                state = self.health[request]
                self._publish_health(
                    request, state.check_age(now, timedelta(seconds=max_age))
                )
                if state.state == "stale" and state.reason == "age_limit":
                    self._protection_refresh.add(request)

    def advance_subscriptions(self, instruments, *, quotes, priority=(), version=0):
        """按最新目标推进一个网络动作。先为换入预留配额，下一拍重新核对。"""
        bars, wanted, existing = self._validated(instruments, quotes)
        if self._disconnected or not self.api.client.isConnected():
            raise ConnectionError("IBKR 行情连接已断开")
        now = time.monotonic()
        if self._conflicts and now >= self._next_review:
            self._next_review = now + 1
            self._review_quotes()
        self.next_change = None
        urgent = set(priority)
        if self._reserved_bar not in wanted:
            self._reserved_bar = None
        with self._lock:
            stamp = datetime.now(UTC)
            # 每代至少有过一份有效双边回报才允许刷新一次。无首报时不循环拆订。
            silent = {
                key
                for key, req in existing.items()
                if key in wanted
                and key[1] == "quote"
                and key[0] in urgent
                and self.health[req].state == "stale"
                and self.health[req].reason == "age_limit"
                and self._quote_seq.get(req, 0)
                and (
                    req in self._protection_refresh
                    or (stamp - self.health[req].since).total_seconds() >= 2
                    and (stamp - self._sent[req]).total_seconds() >= 15
                )
            }
            restoring = {k for k in silent if existing[k] in self._protection_refresh}
            retry = {
                key
                for key, req in existing.items()
                if key in wanted
                and (
                    self.health[req].state == "unavailable"
                    or (
                        key[1] == "quote"
                        and key[0] in urgent
                        and self.health[req].state == "invalid"
                        and (datetime.now(UTC) - self.health[req].since).total_seconds()
                        >= 30
                    )
                )
            }
            retry.update(silent)
            prior_state = {k: self.health[existing[k]].since for k in retry}
            pending = [
                k
                for k in wanted
                if k not in self._suspended and (k not in existing or k in retry)
            ]
            due = {
                k: max(self._retry.get(k, (0, 0))[1], self._quota_due.get(k, 0))
                for k in pending
            }
            extra = [k for k in existing if k not in wanted]
            # 原请求已确定拒绝时不能一直占满所有线路，否则同一网关连逐票复核都无法进行。
            # 只退一个模拟报价，冲突和退避仍保留。核实后按原流程以新编号订阅。
            config = getattr(self.api, "config", None)
            if (
                not extra
                and not pending
                and self._conflicts
                and config
                and config.profile_id
                and config.environment.value == "paper"
                and len(existing) == config.market_data_line_limit
            ):
                for key, (request, _) in self._conflicts.items():
                    if (
                        key[1] == "quote"
                        and existing.get(key) == request
                        and self.health[request].reason == "ibkr_10197"
                    ):
                        extra.append(key)
                        break
        if not pending and not extra:
            return
        if now < self._last_change + 0.1:
            self.next_change = self._last_change + 0.1
            return
        available = [k for k in pending if due[k] <= now]
        self.next_change = min((d for d in due.values() if d > now), default=None)
        if not available and pending:
            return

        # 密集的静默刷新不能垄断冷启动。留一次新增机会，撤掉的关键席仍优先补回。
        def priority_key(item):
            """故障恢复和新关键席优先。静默续订与实际缺席交替，先恢复分钟。"""
            if item in restoring:
                return (-1, self._sent[existing[item]], 0)
            if item[0] in urgent and item not in silent:
                return (0, item in retry, item[1] != "quote")
            if item in silent:
                return (3 if self._renewed_silent else 1, self._sent[existing[item]], 0)
            return (2, item in retry, item[1] != "five_second_bar")

        key = (
            min(
                available,
                key=priority_key,
            )
            if available
            else None
        )
        victim = None
        if key in retry:
            victim = key
        elif key is None:
            victim = extra[0]
        elif sum(k[1] == key[1] for k in existing) >= sum(
            k[1] == key[1] for k in wanted
        ):
            victim = next(k for k in extra if k[1] == key[1])
        count = int(
            key is not None
            and key[1] == "five_second_bar"
            and key != self._reserved_bar
        )
        try:
            self.api.reserve_market_subscriptions(
                count, total=len(existing) + int(victim is None)
            )
        except (MarketLinesBusy, MarketQuotaWait) as error:
            if key is None:
                raise
            self._quota_due[key] = now + (getattr(error, "wait_seconds", None) or 1)
            self.next_change = now + 0.1
            self.output.put_nowait(
                (
                    "market_subscription",
                    dict(
                        version=version,
                        key=key,
                        state=type(error).__name__,
                        retry_in=self._quota_due[key] - now,
                    ),
                )
            )
            return
        try:
            if victim is not None:
                request = existing[victim]
                if count:
                    self._reserved_bar = key
                if victim in retry:
                    # 额度申请期间可能已经恢复，接收回调与撤销旧身份必须互斥。
                    with self._lock:
                        if self.health[request].since != prior_state[victim]:
                            return
                        self._pending_retry[victim] = self.health[request]
                        self._forget(request, self.requests[request])
                        if victim in silent:
                            self._renewed_silent = True
                    if self.api.client.isConnected():
                        self._cancel(request, victim[1])
                else:
                    self._remove(request)
                if key is None:
                    self.api.reserve_market_subscriptions(0, total=len(existing) - 1)
            else:
                request = self._add(
                    key, wanted[key], self._pending_retry.pop(key, None)
                )
                if key[0] not in urgent:
                    self._renewed_silent = False
                if key == self._reserved_bar:
                    self._reserved_bar = None
            self._last_change = time.monotonic()
            self.next_change = self._last_change + 0.1
            if not self.api.client.isConnected():
                raise ConnectionError("IBKR 行情变更中连接中断")
            self.instruments = {
                row.symbol: row
                for req, row in self.requests.items()
                if self.request_kinds[req] == "five_second_bar"
            }
            self.output.put_nowait(
                (
                    "market_subscription",
                    dict(
                        version=version,
                        request=request,
                        key=victim or key,
                        state="canceled" if victim else "sent",
                        at=datetime.now(UTC).isoformat(),
                    ),
                )
            )
        except BaseException:
            self._failed = True
            raise

    def _pace(self, enabled: bool) -> None:
        """轮巡时每秒至多操作十个请求，为同网关其他客户预留消息空间。"""
        if enabled:
            remaining = self._last_change + 0.1 - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            self._last_change = time.monotonic()

    def _remove(self, request: int) -> None:
        """取消已知请求，清除报价缓存或该合约的未完成分钟。"""
        row = self.requests[request]
        kind = self.request_kinds[request]
        with self._lock:
            self._forget(request, row)
        if self.api.client.isConnected():
            self._cancel(request, kind)

    def _forget(self, request, row):
        """先撤销本地请求身份，使取消期间的旧回调不再有效。"""
        self._sent.pop(request, None)
        self._quote_seq.pop(request, None)
        self._protection_refresh.discard(request)
        self.cancelled_requests.append(request)
        if self.request_kinds[request] == "quote":
            self.api.quotes.pop(request, None)
            self.output.put(
                (
                    "market_invalid_quote",
                    {
                        "symbol": row.symbol,
                        "instrument_id": row.instrument_id,
                        "at": datetime.now(UTC).isoformat(),
                        "provider": "ibkr",
                        "reason": "subscription_cancelled",
                    },
                ),
                block=False,
            )
        else:
            self.bar_progress.pop(request)
            self.aggregator.reset(row.con_id)
        errors = getattr(self.api, "request_errors", None)
        if errors is not None:
            errors.pop(request, None)
        del self.request_kinds[request], self.requests[request], self.health[request]

    def _publish_health(self, request: int, event: dict | None) -> None:
        """状态变化与行情进入同一有序事件队列；每次变更只通知一次。"""
        if event is not None:
            self.output.put(
                (
                    "market_health",
                    {
                        "provider": "ibkr",
                        "request": request,
                        "instrument_id": self.requests[request].instrument_id,
                        "stream": self.request_kinds[request],
                        **event,
                    },
                ),
                block=False,
            )

    def request_failed(
        self, request: int, reason: str, *, disconnected: bool = False
    ) -> None:
        """隔离受影响的订阅，丢弃旧双边缓存或未完成分钟，保留有效水位。"""
        if self.health[request].state == "disconnected":
            return
        state = "disconnected" if disconnected else "unavailable"
        if not disconnected and self.health[request].state != "unavailable":
            key = (self.requests[request].instrument_id, self.request_kinds[request])
            count, _ = self._retry.get(key, (0, 0))
            self._retry[key] = (
                min(count + 1, 8),
                time.monotonic() + min(300, 5 * 2**count),
            )
        key = (self.requests[request].instrument_id, self.request_kinds[request])
        event = self.health[request].change(state, datetime.now(UTC), reason)
        if not disconnected:
            count, due = self._retry[key]
            if (
                reason in {"ibkr_354", "ibkr_10089", "ibkr_10197"}
                or reason.startswith("market_data_type_")
                or count >= 8
            ):
                self._suspended.add(key)
                self._conflicts.pop(key, None)
                if reason == "ibkr_10197":
                    self._conflicts[key] = (request, datetime.now(UTC))
            if event is not None:
                if key in self._suspended:
                    event["recovery"] = (
                        "verify_session"
                        if reason == "ibkr_10197"
                        else "verify_subscription"
                    )
                else:
                    event["retry_in_seconds"] = max(0.0, due - time.monotonic())
        self._publish_health(request, event)
        if self.request_kinds[request] == "quote":
            raw = self.api.quotes.get(request)
            if raw is not None:
                raw["prices"].clear()
                raw.pop("data_type", None)
        else:
            self.aggregator.reset(self.requests[request].con_id)

    def _review_quotes(self):
        """有挂起时才在回调锁外检查操作记录，失败仅保留该报价的限制。"""
        from .persistence import PaperQuoteReview, account_directory

        config = getattr(self.api, "config", None)
        if not config or not config.profile_id or config.environment.value != "paper":
            return
        folder = account_directory(config) / "quote-reviews" / self.connection_id
        try:
            reviews = sorted(folder.iterdir())
        except FileNotFoundError:
            return
        except OSError as error:
            self._publish_review_error(folder.name, error)
            return
        for path in reviews:
            if path.suffix != ".json" or path.name in self._seen_reviews:
                continue
            try:
                row = PaperQuoteReview.model_validate_json(path.read_bytes())
                row.verify(
                    config, self.connection_id, self.api.clientid, datetime.now(UTC)
                )
                with self._lock:
                    match = self._conflicts.get((row.instrument_id, "quote"))
                    if not match or match[0] != row.request:
                        raise PermissionError("未找到原报价拒绝")
                self.confirm_session(
                    connection=row.connection,
                    request=row.request,
                    checked_at=row.checked_at,
                    conflict_cleared=row.conflict_cleared,
                    entitlement_verified=row.entitlement_verified,
                )
            except (OSError, ValueError) as error:
                self._publish_review_error(path.name, error)
            self._seen_reviews.add(path.name)

    def _publish_review_error(self, name, error):
        """核验失败留下可查证的行情事件，不污染交易故障或暴露记录内容。"""
        self.output.put_nowait(
            (
                "market_subscription",
                dict(
                    state="session_review_rejected",
                    connection=self.connection_id,
                    receipt=name,
                    reason=type(error).__name__,
                ),
            )
        )

    def confirm_session(
        self, *, connection, request, checked_at, conflict_cleared, entitlement_verified
    ):
        """经受管端明确核验后只释放这一次冲突，沿用原退避、配额和换代控制。"""
        with self._lock:
            now = datetime.now(UTC)
            if (
                connection != self.connection_id
                or self._disconnected
                or not self.api.client.isConnected()
                or conflict_cleared is not True
                or entitlement_verified is not True
                or checked_at.tzinfo is None
                or not 0 <= (now - checked_at).total_seconds() <= 30
            ):
                raise PermissionError("会话和权限核验不完整或已过时")
            matches = [
                key
                for key, (old, at) in self._conflicts.items()
                if old == request and at <= checked_at
            ]
            if len(matches) != 1 or matches[0] not in self._suspended:
                raise PermissionError("未找到本次行情冲突")
            key = matches[0]
            self.output.put_nowait(
                (
                    "market_subscription",
                    dict(
                        state="session_verified",
                        connection=connection,
                        previous_request=request,
                        key=key,
                        checked_at=checked_at.isoformat(),
                    ),
                )
            )
            del self._conflicts[key]
            self._suspended.remove(key)
        self.wake(reason="session_verified")

    def subscriptions_preserved(self):
        """1102 保留现有请求号。双边重新取证，已失效连接仍须独立重建。"""
        with self._lock:
            if self._disconnected:
                return
            for req, kind in self.request_kinds.items():
                state = self.health[req]
                if kind != "quote" or state.state in {"disconnected", "unavailable"}:
                    continue
                raw = self.api.quotes.get(req)
                if raw is not None:
                    raw["prices"].clear()
                event = state.change(
                    "waiting", datetime.now(UTC), "awaiting_restored_prices"
                )
                self._publish_health(req, event)

    def disconnected(self, reason: str) -> None:
        """使本连接所有订阅失效，迟到回调不可恢复该连接的行情。"""
        with self._lock:
            if self._disconnected:
                return
            self._disconnected = True
            self.output.put(
                (
                    "market_health",
                    {
                        "provider": "ibkr",
                        "scope": "connection",
                        "severity": "error",
                        "state": "disconnected",
                        "reason": reason,
                        "at": datetime.now(UTC).isoformat(),
                    },
                ),
                block=False,
            )
            for request in self.requests:
                self.request_failed(request, reason, disconnected=True)

    def poll_health(self, *, quote_age: float, minute_age: float) -> None:
        """由调用方提供时限，即使整条流静默也能产生状态变化。"""
        if min(quote_age, minute_age) <= 0:
            raise ValueError("行情时效必须为正")
        limits = {
            "quote": timedelta(seconds=quote_age),
            "five_second_bar": timedelta(seconds=minute_age),
        }
        with self._lock:
            self.age_limits = limits
            now = datetime.now(UTC)
            for request, state in self.health.items():
                self._publish_health(
                    request, state.check_age(now, limits[self.request_kinds[request]])
                )

    def decision_quotes(self, instruments, clock, max_age):
        """在回调锁内一次核对当前请求和双侧时刻。只返回不可变报价与诊断副本。"""
        from qrs.brokers.contracts import BrokerQuote

        if not 0 < max_age <= 30 or len(set(instruments)) != len(instruments):
            raise ValueError("决策时效或报价名单无效")
        with self._lock:
            if self._disconnected or not self.api.client.isConnected():
                raise ConnectionError("行情连接已失效")
            at = clock.now()
            selected = {}
            for req, item in self.requests.items():
                if (
                    self.request_kinds[req] == "quote"
                    and item.instrument_id in instruments
                ):
                    if item.instrument_id in selected:
                        raise ValueError("重复行情请求")
                    selected[item.instrument_id] = req
            quotes, details = {}, {}
            for key in instruments:
                req = selected.get(key)
                row = details[key] = dict(request=req, reason="not_subscribed")
                if req is None:
                    continue
                item = self.requests[req]
                health = self.health[req]
                raw = self.api.quotes.get(req, {})
                prices = raw.get("prices", {})
                row.update(
                    symbol=item.symbol,
                    sequence=self._quote_seq.get(req, 0),
                    sent_at=self._sent[req].isoformat(),
                    state=health.state,
                )
                if health.state != "live" or raw.get("data_type") != 1:
                    row["reason"] = health.reason or health.state
                    continue
                if not {"1", "2"} <= prices.keys():
                    row["reason"] = "one_sided"
                    continue
                bid, ask = prices["1"], prices["2"]
                first, second = (
                    datetime.fromisoformat(x["received_at"]) for x in (bid, ask)
                )
                row.update(bid_at=first.isoformat(), ask_at=second.isoformat())
                oldest = min(first, second)
                if (
                    max(first, second) > at
                    or oldest < self._sent[req]
                    or oldest != health.last_valid_at
                ):
                    row["reason"] = "clock_or_generation"
                elif (at - oldest).total_seconds() > max_age:
                    row["reason"] = "age_limit"
                elif not 0 < bid["price"] <= ask["price"] < 1e100:
                    row["reason"] = "invalid_spread"
                else:
                    if item.symbol in quotes:
                        raise ValueError("决策标的身份不唯一")
                    quotes[item.symbol] = BrokerQuote(
                        symbol=item.symbol,
                        bid=bid["price"],
                        ask=ask["price"],
                        observed_at=oldest,
                    )
                    row["reason"] = None
            return (
                at,
                quotes,
                dict(connection=self.connection_id, at=at.isoformat(), items=details),
            )

    def broker_quote(self, symbol: str):
        """返回活动证券的实时报价；使用最早一侧接收时间核验新鲜度。"""
        from qrs.brokers.contracts import BrokerQuote, QuoteUnavailable

        with self._lock:
            requests = [
                key
                for key, row in self.requests.items()
                if row.symbol == symbol and self.request_kinds[key] == "quote"
            ]
            if not requests:
                raise QuoteUnavailable(symbol, "正在等待实时报价订阅")
            if len(requests) != 1:
                raise ValueError(f"{symbol} 缺少唯一的实时报价订阅")
            key = requests[0]
            raw = self.api.quotes.get(key, {})
            prices = raw.get("prices", {})
            if (
                self.health[key].state != "live"
                or raw.get("data_type") != 1
                or not {"1", "2"} <= prices.keys()
            ):
                raise QuoteUnavailable(symbol, "尚无已核验的实时双边报价")
            bid, ask = prices["1"], prices["2"]
            at = min(datetime.fromisoformat(row["received_at"]) for row in (bid, ask))
            if not 0 <= (datetime.now(UTC) - at).total_seconds() <= 30:
                raise QuoteUnavailable(symbol, "报价过期或尚未到达")
            return BrokerQuote(
                symbol=symbol, bid=bid["price"], ask=ask["price"], observed_at=at
            )

    def active_quotes(self) -> set[str]:
        """返回实际已建立的报价请求集合，退避期间未发送的请求不计作尝试。"""
        with self._lock:
            return {
                row.instrument_id
                for request, row in self.requests.items()
                if self.request_kinds[request] == "quote"
            }

    def cooling_quotes(self) -> set[str]:
        """公布短期拒权或错误后仍处于退避期的标的。"""
        with self._lock:
            now = time.monotonic()
            return {
                key
                for (key, kind), (_, due) in self._retry.items()
                if kind == "quote" and due > now
            } | {key for key, kind in self._suspended if kind == "quote"}

    def _valid(
        self,
        request: int,
        market_at: datetime,
        now: datetime,
        quote: MarketQuote | None = None,
    ) -> None:
        """确认水位，先交付有效价格，再通知调用方行情恢复。"""
        state = self.health[request]
        if quote is not None:
            self._quote_seq[request] = self._quote_seq.get(request, 0) + 1
        event = state.observe(
            market_at, now, self.age_limits.get(self.request_kinds[request])
        )
        if state.state == "live":
            self._protection_refresh.discard(request)
            self._retry.pop(
                (self.requests[request].instrument_id, self.request_kinds[request]),
                None,
            )
            if quote is not None and state.last_valid_at == market_at:
                self.output.put(("quote", quote), block=False)
        self._publish_health(request, event)

    def quote(self, request: int) -> None:
        """将双边回报规范化，保留接收时间语义。"""
        if self.request_kinds.get(request) != "quote" or self.health[request].state in {
            "disconnected",
            "unavailable",
        }:
            return
        try:
            self._quote(request)
        except (ValueError, TypeError, KeyError, ArithmeticError) as error:
            event = self.health[request].change(
                "invalid", datetime.now(UTC), "invalid_quote_fact"
            )
            if event is not None:
                event["detail"] = str(error)
                self._publish_health(request, event)
            if request in self.api.quotes:
                self.api.quotes[request]["prices"].clear()

    def _quote(self, request: int) -> None:
        """校验券商双边值与时间，只发布可验证的报价。"""
        raw = self.api.quotes[request]
        if raw.get("data_type") != 1:
            if "data_type" in raw:
                self.request_failed(request, f"market_data_type_{raw['data_type']}")
            return
        if not {"1", "2"} <= raw["prices"].keys():
            return
        bid, ask = raw["prices"]["1"], raw["prices"]["2"]
        if not (isfinite(bid["price"]) and isfinite(ask["price"])):
            raise ValueError(f"双边价格含非有限值 {bid['price']!r}, {ask['price']!r}")
        if not 0 < bid["price"] <= ask["price"] < 1e100:
            event = self.health[request].change(
                "invalid", datetime.now(UTC), "nonpositive_or_crossed_bid_ask"
            )
            if event is None:
                return
            self._publish_health(request, event)
            self.output.put(
                (
                    "market_invalid_quote",
                    {
                        "symbol": self.requests[request].symbol,
                        "at": datetime.now(UTC).isoformat(),
                        "provider": "ibkr",
                        "reason": "nonpositive_or_crossed_bid_ask",
                        "bid": bid,
                        "ask": ask,
                    },
                ),
                block=False,
            )
            return
        received = min(datetime.fromisoformat(row["received_at"]) for row in (bid, ask))
        value = MarketQuote(
            instrument_id=self.requests[request].instrument_id,
            bid=bid["price"],
            ask=ask["price"],
            market_at=received,
            received_at=datetime.now(UTC),
            provider="ibkr",
            feed="realtime",
            coverage=self.config.coverage,
            timestamp_semantics="local_receipt",
        )
        self._valid(request, received, value.received_at, quote=value)

    def bar(
        self,
        request: int,
        timestamp: int,
        open_: float,
        high: float,
        low: float,
        close: float,
        volume: Any,
        wap: Any,
        count: int,
        *,
        received_at: datetime,
    ) -> None:
        """复用已有严格五秒聚合器后输出统一分钟事件。"""
        if (
            self.request_kinds.get(request) != "five_second_bar"
            and request not in self.cancelled_requests
        ):
            self.output.put(
                ("market_unmatched_bar", {"request": request, "timestamp": timestamp}),
                block=False,
            )
            return
        if request in self.health and self.health[request].state in {
            "disconnected",
            "unavailable",
        }:
            return
        try:
            self._bar(
                request,
                timestamp,
                open_,
                high,
                low,
                close,
                volume,
                wap,
                count,
                received_at,
            )
        except (ValueError, ArithmeticError, TypeError, RuntimeError) as error:
            if self.request_kinds.get(request) != "five_second_bar":
                raise
            self.aggregator.reset(self.requests[request].con_id)
            event = self.health[request].change(
                "invalid", datetime.now(UTC), "invalid_minute_fact"
            )
            if event is not None:
                event.update(detail=str(error), timestamp=timestamp)
            self._publish_health(request, event)
            if event is not None:
                self.output.put(
                    (
                        "market_gap",
                        {
                            "symbol": self.requests[request].symbol,
                            "reason": str(error),
                            "received_at": event["at"],
                        },
                    ),
                    block=False,
                )

    def _bar(
        self,
        request: int,
        timestamp: int,
        open_: float,
        high: float,
        low: float,
        close: float,
        volume: Any,
        wap: Any,
        count: int,
        received_at: datetime,
    ) -> None:
        """复用已有严格五秒聚合器后输出统一分钟事件。"""
        if request in self.cancelled_requests:
            self.output.put(
                (
                    "market_cancelled_bar",
                    {
                        "request": request,
                        "timestamp": timestamp,
                        "reason": "callback_after_local_cancellation",
                        "open": open_ if isfinite(open_) else str(open_),
                        "high": high if isfinite(high) else str(high),
                        "low": low if isfinite(low) else str(low),
                        "close": close if isfinite(close) else str(close),
                        "volume": str(volume),
                        "wap": str(wap),
                        "count": count,
                    },
                ),
                block=False,
            )
            return
        instrument = self.requests[request]
        progress = self.bar_progress[request]
        progress["callbacks"] += 1
        try:
            started = datetime.fromtimestamp(timestamp, UTC)
        except OSError as error:
            raise ValueError(f"IBKR 五秒时刻超出范围 {timestamp}") from error
        progress["last_started_at"] = started.isoformat()
        progress["last_received_at"] = received_at.isoformat()
        raw = IbkrFiveSecondBar(
            con_id=instrument.con_id,
            instrument_id=instrument.instrument_id,
            started_at=started,
            received_at=received_at,
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=float(volume),
            wap=float(wap),
            count=count,
        )
        if progress["callbacks"] == 1:
            self.output.put(
                (
                    "market_first_bar",
                    {
                        "request": request,
                        "symbol": instrument.symbol,
                        "bar": raw.model_dump(mode="json"),
                        "received_at": progress["last_received_at"],
                    },
                ),
                block=False,
            )
        try:
            completed = self.aggregator.add(raw)
        except RuntimeError as exc:
            if "缺口" not in str(exc):
                raise
            self.output.put(
                (
                    "market_gap",
                    {
                        "symbol": instrument.symbol,
                        "reason": str(exc),
                        "received_at": datetime.now(UTC).isoformat(),
                    },
                ),
                block=False,
            )
            self._publish_health(
                request,
                self.health[request].change("invalid", datetime.now(UTC), str(exc)),
            )
            self.aggregator.reset(instrument.con_id)
            self.aggregator.add(raw)
            return
        if completed is not None:
            last = self.emitted_minute.get(completed.con_id)
            if last is not None and completed.started_at < last:
                raise ValueError("已公布水位之前的分钟不能重新发布")
            revision = last == completed.started_at
            if not revision:
                progress["complete_minutes"] += 1
            self.output.put(
                (
                    "market_bar_components",
                    {
                        "con_id": completed.con_id,
                        "instrument_id": completed.instrument_id,
                        "started_at": completed.started_at.isoformat(),
                        "received_at": datetime.now(UTC).isoformat(),
                        "request": request,
                        "callback_at": progress["last_received_at"],
                        "slices": [
                            row.model_dump(mode="json")
                            for row in self.aggregator.components(completed)
                        ],
                    },
                ),
                block=False,
            )
            assert isinstance(instrument, InstrumentSubscription)
            value = MarketMinute(
                **completed.model_dump(
                    exclude={"con_id", "wap", "transactions", "source"}
                ),
                received_at=datetime.now(UTC),
                turnover=completed.wap * completed.volume * instrument.multiplier,
                transactions=completed.transactions,
                provider="ibkr",
                feed="realtime",
                coverage=self.config.coverage,
                revision=revision,
            )
            self.emitted_minute[completed.con_id] = completed.started_at
            if callable(getattr(type(self.output), "put_bar", None)):
                self.output.put_bar(value, request, self.connection_id)
            else:
                self.output.put(("bar", value), block=False)
            self._valid(request, value.ended_at, value.received_at)

    def subscription_diagnostics(self) -> list[dict[str, Any]]:
        """按实际请求列出订阅类型和五秒接收进度，零回调明确保留。"""
        with self._lock:
            now = datetime.now(UTC)
            return [
                {
                    "request": request,
                    "instrument_id": instrument.instrument_id,
                    "symbol": instrument.symbol,
                    "kind": self.request_kinds[request],
                    "sent_at": self._sent[request].isoformat(),
                    "health": self.health[request].snapshot(now),
                    **self.bar_progress.get(request, {}),
                }
                for request, instrument in sorted(self.requests.items())
            ]

    def _cancel(self, request: int, kind: str) -> None:
        """只撤销编号实际绑定的订阅类型。"""
        if kind == "quote":
            self.api.client.cancelMktData(request)
        else:
            self.api.client.cancelRealTimeBars(request)

    def close(self) -> None:
        """撤销自己建立的所有行情订阅。"""
        allocated = bool(self.requests) or self._failed
        for request in list(self.requests):
            self._remove(request)
        self.instruments.clear()
        if allocated and self.api.client.isConnected():
            self.api.reserve_market_subscriptions(0, total=0)
