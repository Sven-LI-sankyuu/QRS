"""由部署管理的有限席位、应到分钟、补数及单次交付。策略只提供需求、特征和已知覆盖。"""

import queue
import time
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from qrs.data.instruments.quote_schedule import QuoteRotation

from .input_resources import MarketInbox, allocate_inputs

MINUTE = timedelta(minutes=1)


class ScheduledMarketInputs:
    """沿用受管事件循环与检查点。具体输入声明来源、交易日、行情需求和缺失影响。"""

    def __init__(
        self, core, *, config, timezone, fixed, funding, quote_age, uses_turnover=True
    ):
        """持有配置与有界收件箱，权限和合约由正式绑定入口核验。"""
        self.config = config
        self.timezone = ZoneInfo(timezone)
        self.fixed = tuple(fixed)
        self.funding = tuple(funding)
        self.quote_age = quote_age
        self.uses_turnover = uses_turnover
        self.wait = timedelta(seconds=config.minute_delivery_wait_seconds)
        self.close_wait = self.wait * 2
        if (
            quote_age <= 0
            or not set(funding) <= set(fixed)
            or not config.quote_rotation
        ):
            raise ValueError("行情需求或支付依赖不完整")
        self.interval = timedelta(seconds=config.quote_rotation.interval_seconds)
        if self.interval <= timedelta(0):
            raise ValueError("轮换间隔不足一微秒")
        self.core = core
        self.provider = None
        self.reserved_quotes = 0
        self.inbox = MarketInbox(maxsize=100000)
        self.connection = uuid4().hex
        self.live_bars, self.inflight, self.gaps, self.retry = {}, {}, {}, {}
        self.filled_history = set()
        self.receipts = {}
        self.sealed = {}
        self.sent_at = {}
        self.prefix = None
        self.resume_boundary = None
        self.handoff = None
        self.evidence, self.late = [], []
        self.signature = ()
        self.condition_checks = []
        self.urgent = False
        self.pending_bars = {}
        self.quotes = {}
        self.rotation = QuoteRotation(config.quote_rotation)
        self.state = {
            "booted": False,
            "seen_conditions": [],
            "version": 0,
            "quotes": [],
            "displaced": [],
            "expected": {},
            "subscriptions": {},
            "round_pending": False,
            "continuous": [],
            "last_rotation": None,
            "close_emitted": False,
            "continuous_changed_at": None,
            "protected": [],
        }

    def start_after_handoff(self, receipt):
        """新发布沿用已核策略状态。旧连接缺口单列，历史只供预热，禁止重放动作。"""
        if self.provider or self.resume_boundary or self.state["booted"]:
            raise ValueError("持仓交接只能在新发布首次订阅前执行")
        self.handoff = receipt

    def bind_inputs(self, resources, now):
        """先核对合约与有效需求，再开行情，恢复只消费水位后的事件。"""
        instruments = resources.instruments()
        self.instruments = {r.instrument_id: r for r in instruments}
        if (
            len(self.instruments) != len(instruments)
            or not set(self.fixed) <= self.instruments.keys()
        ):
            raise ValueError("行情合约重复或固定需求缺项")
        self.lineage = self.session_inputs(now)
        self.opened = datetime.fromisoformat(self.lineage["session_open"])
        self.closed = datetime.fromisoformat(self.lineage["session_close"])
        if self.handoff:
            if (
                self.handoff["revision"] != self.lineage["revision"]
                or not self.opened
                <= datetime.fromisoformat(self.handoff["through"])
                <= now
                < self.closed
                or any(row["expires"] > now for row in self.conditions.values())
            ):
                raise ValueError("持仓接续必须同日同输入且旧入场条件均已结束")
            self.state["booted"] = True
            self.evidence.append(
                dict(
                    kind="protected_handoff_gap",
                    start=self.handoff["through"],
                    resumed=now.isoformat(),
                    previous=self.handoff["boundary"],
                )
            )
        if (
            not self.opened.tzinfo
            or not self.closed.tzinfo
            or self.closed <= self.opened
        ):
            raise ValueError("行情交易时段无效")
        self._bind_targets()
        if not set(self.defaults) <= self.instruments.keys():
            raise ValueError("行情需求超出冻结集合")
        self.provider = resources.open_stream(self.config, self.inbox)
        self.connection = self.provider.connection_id
        floor = min(self.closed, max(self.opened, now.replace(second=0, microsecond=0)))
        self.through = (
            datetime.fromisoformat(self.state["through"])
            if "through" in self.state
            else floor
        )
        self.state["through"] = self.through.isoformat()
        self.next_start = self.through + len(self.state["expected"]) * MINUTE
        if self.resume_boundary:
            if self.resume_boundary["received"] != self.resume_boundary["consumed"]:
                raise ValueError("恢复前收件箱仍有未持久化输入，需核对行情原件")
            if any(
                set(keys) - self.pending_bars.get(stamp, {}).keys()
                for stamp, keys in self.state["expected"].items()
            ):
                raise ValueError("中断时仍有旧连接分钟未齐，需核实缺口")
            if (
                self.through + len(self.state["expected"]) * MINUTE < floor
                and self.through < self.closed
            ):
                raise ValueError("行情中断跨过未交付分钟，禁止按当前名单补交易")
            self.evidence.append(
                dict(
                    kind="reconnect",
                    previous=self.resume_boundary,
                    connection=self.connection,
                )
            )
            self.resume_boundary = None
        self.last_input = self.heartbeat = now
        self._freeze_minutes(now)
        self._schedule(now, initial=True)
        if self.handoff:
            # 原持仓均有独立保护，旧条件已过期。首次建流按券商共享配额和节奏
            # 一次提交已核名单，避免每次重订静默报价都抢在分钟线之前。
            self.provider.update_subscriptions(
                [self.instruments[k] for k in self.state["continuous"]],
                quotes=[self.instruments[k] for k in self.state["quotes"]],
            )
        self._apply(now)

    def minute_promotions(self, now, targets):
        """可选的业务排序。未声明时不替换连续分钟标的。"""
        return (), 0

    def _schedule(self, now, *, initial=False):
        """声明本轮硬需求、观察顺序和候选，交由本次输入资源统一分配。"""
        state = self.state
        hard, soft = self._requirements(now)
        if not (hard | set(soft)) <= self.instruments.keys() or len(soft) != len(
            set(soft)
        ):
            raise ValueError("新增需求重复或超出已核验合约")
        due = (
            not state["last_rotation"]
            or now >= datetime.fromisoformat(state["last_rotation"]) + self.interval
        )
        targets = self._targets() if due else {}
        promotions, limit = (), 0
        if due and not initial and self.inbox.snapshot()[2] < 1:
            promotions, limit = self.minute_promotions(now, targets)
            if (
                not set(promotions) <= targets.keys()
                or len(promotions) != len(set(promotions))
                or limit < 0
            ):
                raise ValueError("晋级候选重复或超出本轮范围")
        allocate_inputs(
            state,
            self.rotation,
            now,
            hard=hard,
            soft=list(soft),
            fixed=self.fixed,
            bars=self.config.max_symbols,
            defaults=self.defaults,
            targets=targets,
            available=self.live_bars.keys() - self.gaps.keys(),
            promotions=promotions,
            promotion_limit=limit,
            due=due,
            interval=self.interval,
        )

    def _apply(self, now):
        """实际请求与意图逐项核账，重订使旧报价立即失效。"""
        state = self.state
        # 上批仍在等尾片时，新一批可能已经开始。只保留原连接上仍有效的原票。
        pinned = {
            key
            for batch in state["subscriptions"].values()
            if batch["connection"] == self.connection
            for key, request in batch["requests"].items()
            if self.live_bars.get(key) == request
        }
        planned = state["continuous"]
        retained = [k for k in self.live_bars if k in pinned]
        requested = (retained + [k for k in planned if k not in pinned])[
            : self.config.max_symbols
        ]
        desired = state["quotes"]
        if self.reserved_quotes:
            free = self.rotation.config.slots - self.reserved_quotes
            if free < len(state["protected"]):
                raise ValueError("预留后无法覆盖必要的报价请求")
            desired = list(dict.fromkeys([*state["protected"], *desired]))[:free]
        self.provider.advance_subscriptions(
            [self.instruments[k] for k in requested],
            quotes=[self.instruments[k] for k in desired],
            priority=state["protected"],
            version=state["version"],
        )
        diagnostics = self.provider.subscription_diagnostics()
        previous_bars = self.live_bars
        self.live_bars = {
            r["instrument_id"]: r["request"]
            for r in diagnostics
            if r["kind"] == "five_second_bar"
        }
        self.sent_at = {
            r["instrument_id"]: datetime.fromisoformat(r["sent_at"])
            for r in diagnostics
            if r["kind"] == "five_second_bar"
        }
        if self.provider.connection_id != self.connection:
            raise ConnectionError("行情来源已换代，禁止沿用原连接")
        if self.live_bars != previous_bars:
            self._find_gaps()
        sent = {
            r["instrument_id"]: datetime.fromisoformat(r["sent_at"]).timestamp()
            for r in diagnostics
            if r["kind"] == "quote"
        }
        self.rotation.reconcile(sent, self.instruments.keys())
        state["displaced"] = [
            k for k in state["displaced"] if k not in sent or k not in state["quotes"]
        ]
        if state["round_pending"] and sent.keys() == set(state["quotes"]):
            self.rotation.applied(
                tuple(state["quotes"]),
                self.instruments.keys(),
                max(now.timestamp(), max(sent.values(), default=0)),
            )
            state["round_pending"] = False
        for key in list(self.quotes):
            if key not in sent or self.quotes[key].market_at.timestamp() < sent[key]:
                self.quotes.pop(key)

    def _freeze_minutes(self, now):
        """在任何换位之前固定分钟起点实际订阅，跨过的时点全部保留。"""
        while self.next_start <= now and self.next_start < self.closed:
            ended = self.next_start + MINUTE
            targets = set(
                self.state["continuous"]
                or list(self.defaults)[: self.config.max_symbols]
            )
            selected = {
                k: v
                for k, v in self.live_bars.items()
                if k in targets
                and self.sent_at.get(k, self.next_start) <= self.next_start
            }
            self.state["expected"][ended.isoformat()] = sorted(selected)
            self.state["subscriptions"][ended.isoformat()] = dict(
                connection=self.connection,
                requests=selected,
                targets=sorted(targets),
                active=sorted(self.live_bars),
            )
            self.next_start = ended

    def _find_gaps(self):
        """只在已结算分钟中查找首段真实缺口，半根接入单独补。"""
        gaps = {}
        through = self.through
        rows = self.committed_minutes
        size = (through - self.opened) // MINUTE
        for key in self.live_bars:
            known = rows.get(self.instruments[key].symbol, {})
            first = next((i for i in range(size) if i not in known), None)
            if first is not None:
                stop = next((i for i in range(first + 1, size) if i in known), size)
                gaps[key] = self.opened + first * MINUTE, self.opened + stop * MINUTE
        self.gaps = gaps

    def _match_overlap(self, previous, row):
        """跨通道仅允许成交额归集差异。涉及价格、成交量、笔数或明确修订仍停机。"""
        if self.uses_turnover and previous.get("turnover") != row.turnover:
            raise ValueError("跨通道分钟成交额无法核实或发生修订")
        if row.revision or any(
            previous[k] != getattr(row, k)
            for k in ("open", "high", "low", "close", "volume", "transactions")
        ):
            raise ValueError("跨通道分钟价量或笔数发生修订")

    def _history(self, now):
        """同一连接最多两笔在途，一轮收割一只，空返回不推进覆盖。"""
        for key, (request, generation, start, end) in list(self.inflight.items()):
            rows = self.provider.poll_history(
                request, self.instruments[key].symbol, start, end
            )
            if rows is None:
                continue
            del self.inflight[key]
            if self.live_bars.get(key) != generation:
                self.evidence.append(dict(kind="retired_history", request=request))
                continue
            if len(rows) != (end - start) // MINUTE:
                self.retry[key] = now + timedelta(seconds=15)
                self.evidence.append(
                    dict(
                        kind="incomplete_history",
                        request=request,
                        received=len(rows),
                        start=start.isoformat(),
                        end=end.isoformat(),
                        instrument_id=key,
                    )
                )
            # 已提交的分钟不再从补数通道二次提交。保存重叠回执，供对账复核。
            known = self.committed_minutes.get(self.instruments[key].symbol, {})
            accepted = []
            for row in rows:
                index = (row.started_at - self.opened) // MINUTE
                if (
                    row.instrument_id != key
                    or not start <= row.started_at < end
                    or row.revision
                ):
                    raise ValueError("历史补数身份、区间或修订异常")
                if index in known:
                    self._match_overlap(known[index], row)
                    self.evidence.append(
                        dict(
                            kind="history_after_live",
                            request=request,
                            bar=row.model_dump(mode="json"),
                        )
                    )
                else:
                    self.filled_history.add((key, index))
                    accepted.append(row)
            if len({r.started_at for r in rows}) != len(rows):
                raise ValueError("历史分钟重复，不能证明连续覆盖")
            rows = accepted
            if rows:
                return self._event(
                    "warmup:" + now.isoformat(),
                    "warmup",
                    max(now, max(r.received_at for r in rows)),
                    ended_at=end.isoformat(),
                    bars=[r.model_dump(mode="json") for r in rows],
                    request=request,
                )
        if len(self.inflight) < 2 and self.inbox.snapshot()[2] < 1:
            for key, (start, end) in sorted(
                self.gaps.items(),
                key=lambda item: (item[0] not in self.state["hard"], item[1], item[0]),
            ):
                if key in self.inflight or self.retry.get(key, now) > now:
                    continue
                # 半分钟接入仍可能收到实时回报，沿用同一交付期限。
                if now < end + self.wait:
                    end -= MINUTE
                if end <= start:
                    continue
                request = self.provider.begin_history(
                    self.instruments[key].symbol, start, end
                )
                if request is not None:
                    self.inflight[key] = (request, self.live_bars[key], start, end)
                break
        return None

    def receive_pending(self, now):
        """账户读屏障之间只接收有序事实，不计算策略、不发请求或触碰账户。"""
        if self.provider is not None:
            self._freeze_minutes(now)
            now = self._drain_events(now, limit=64)
            # 完整处理截至当前的前缀才封存。网络仍在等待时不调用策略或读取账户。
            received, consumed, _ = self.inbox.boundary()
            if self.prefix is None and received == consumed:
                end = self.through + MINUTE
                while end <= min(now, self.closed):
                    stamp = end.isoformat()
                    expected = set(self.state["expected"][stamp])
                    members = expected & self.pending_bars.get(stamp, {}).keys()
                    if members == expected or now >= end + self.wait:
                        self.sealed.setdefault(stamp, (now, sorted(members)))
                    end += MINUTE

    def _drain_events(self, now, limit=512):
        """有界读取并保留条件的有序报价，不让单个唤醒遮住同批失效和修订。"""
        watched = {row["symbol"] for row in self.conditions.values()}
        if self.prefix is None:
            self.prefix = self.inbox.boundary()[0]
        for _ in range(limit):
            if len(self.evidence) + len(self.late) >= self.inbox.maxsize:
                raise BufferError("未交付行情证据超出收件箱容量")
            try:
                message, seq, entered = self.inbox.take(self.prefix)
                kind, value, *routing = message
            except queue.Empty:
                break
            if kind == "bar" and routing:
                request, connection = routing
                expected = self.state["subscriptions"].get(value.ended_at.isoformat())
                if connection != self.connection or (
                    expected
                    and (
                        expected["connection"] != connection
                        or expected["requests"].get(value.instrument_id, request)
                        != request
                    )
                ):
                    self.evidence.append(
                        dict(
                            kind="retired_bar",
                            sequence=seq,
                            connection=connection,
                            request=request,
                            instrument_id=value.instrument_id,
                            ended_at=value.ended_at.isoformat(),
                        )
                    )
                    continue
            if kind == "quote":
                key = value.instrument_id
                now = max(now, value.received_at)
                if key in watched:
                    self.evidence.append(
                        dict(
                            kind="condition_quote",
                            sequence=seq,
                            entered_at=entered.isoformat(),
                            connection=self.connection,
                            payload=value.model_dump(mode="json"),
                        )
                    )
                if self.rotation.observe(
                    key, (value.bid + value.ask) / 2, value.market_at.timestamp()
                ):
                    self.quotes[key] = value
                    if key in watched or (watched and key in self.state["protected"]):
                        self.urgent = True
            elif kind == "bar":
                if value.received_at > now:
                    if not routing:
                        raise ValueError("回放使用了当前时钟不可见的分钟")
                    now = max(now, entered)
                if value.revision:
                    raise ValueError("已消费分钟发生修订")
                if self.opened <= value.started_at < value.ended_at <= self.closed:
                    raw = value.model_dump(mode="json")
                    if value.ended_at <= self.through:
                        identity = (
                            value.instrument_id,
                            (value.started_at - self.opened) // MINUTE,
                        )
                        if identity in self.filled_history:
                            symbol = self.instruments[value.instrument_id].symbol
                            committed = self.committed_minutes[symbol][identity[1]]
                            self._match_overlap(committed, value)
                            self.evidence.append(
                                dict(kind="live_after_history", bar=raw)
                            )
                            continue
                        symbol = self.instruments[value.instrument_id].symbol
                        known = self.committed_minutes.get(symbol, {}).get(identity[1])
                        if known is not None:
                            self._match_overlap(known, value)
                            if known.get("turnover") != value.turnover:
                                raise ValueError("同源分钟成交额发生修订")
                            self.evidence.append(
                                dict(kind="duplicate_minute", sequence=seq, bar=raw)
                            )
                            continue
                        self.late.append(raw)
                        continue
                    stamp = value.ended_at.isoformat()
                    prior = self.pending_bars.get(stamp, {}).get(value.instrument_id)
                    if prior is not None:
                        if any(
                            prior[k] != v for k, v in raw.items() if k != "received_at"
                        ):
                            raise ValueError("同一完整分钟出现冲突")
                        self.evidence.append(
                            dict(kind="duplicate_minute", sequence=seq, bar=raw)
                        )
                        continue
                    if (
                        stamp in self.sealed
                        or value.received_at >= value.ended_at + self.wait
                    ):
                        self.late.append(raw)
                        continue
                    self.receipts.setdefault(stamp, {}).setdefault(
                        value.instrument_id,
                        dict(
                            connection=self.connection,
                            sequence=seq,
                            request=routing[0] if routing else None,
                            received_at=value.received_at.isoformat(),
                        ),
                    )
                    batch = self.pending_bars.setdefault(stamp, {})
                    batch[value.instrument_id] = raw
                else:
                    self.evidence.append(
                        dict(
                            kind="outside_regular_session_bar",
                            payload=value.model_dump(mode="json"),
                        )
                    )
            elif kind in {"market_invalid_quote", "market_health"}:
                self.evidence.append(dict(kind=kind, payload=value))
                if value.get("state") == "disconnected":
                    raise ConnectionError("行情连接中断")
                if kind == "market_invalid_quote" or (
                    value.get("stream") == "quote" and value["state"] != "live"
                ):
                    key = value.get("instrument_id") or self.instrument_id(
                        value["symbol"]
                    )
                    lost = self.quotes.pop(key, None)
                    if lost is not None and key in self.state["protected"]:
                        self.urgent = True
                if (
                    value.get("state") == "invalid"
                    and value.get("stream") != "quote"
                    and "缺口" not in str(value.get("reason"))
                ):
                    raise ValueError("行情分钟协议失效")
            elif kind in {"market_slice_revision", "market_bar_revision"}:
                raise ValueError("已消费分钟发生修订")
            elif kind in {
                "market_subscription",
                "market_history_response",
                "market_gap",
                "market_unmatched_bar",
                "market_cancelled_bar",
                "market_first_bar",
                "market_bar_components",
                "market_history_query_failed",
            }:
                self.evidence.append(
                    dict(
                        kind=kind,
                        payload=value,
                        sequence=seq,
                        entered_at=entered.isoformat(),
                        connection=self.connection,
                    )
                )
            else:
                raise ValueError("未声明的行情事件：" + kind)
        if self.inbox.boundary()[1] >= self.prefix:
            self.prefix = None
        return now

    def market_health(self, now):
        """按独立行情责任发布可读水位。账户和连接存活不抵消缺价。"""
        diagnostics = self.provider.subscription_diagnostics()
        visible = [
            v["instrument_id"]
            for v in diagnostics
            if v["kind"] == "quote"
            and v["instrument_id"] in self.state["quotes"]
            and v["health"]["state"] == "live"
            and v["health"].get("last_valid_at")
            and 0
            <= (
                now - datetime.fromisoformat(v["health"]["last_valid_at"])
            ).total_seconds()
            <= self.quote_age
        ]
        state = self.state
        required = state["protected"]
        missing = sorted(set(required) - set(visible))
        return dict(
            at=now.isoformat(),
            connection=self.connection,
            session_open=self.opened.isoformat(),
            session_close=self.closed.isoformat(),
            version=state["version"],
            planned_at=state.get("planned_at"),
            required=required,
            allocated=state["quotes"],
            sent=sorted(self.rotation.current),
            valid=visible,
            missing=missing,
            unserved=state["unserved"],
            block_entries=state["overload"],
            funding_symbols=list(self.funding),
            funding_missing=bool(set(self.funding) & set(missing)),
            funding_checks=self.funding_checks,
            overload=state["overload"],
            displaced=state["displaced"],
            attempted=len(self.rotation.attempts),
            observed=len(self.rotation.marks),
            minute=state.get("minute"),
            continuous=state["continuous"],
            effective_continuous=sorted(self.live_bars),
            history={
                k: [a.isoformat(), b.isoformat()] for k, (a, b) in self.gaps.items()
            },
            condition_checks=self.condition_checks,
            seats={
                k: "required"
                if k in state["hard"]
                else "condition"
                if k in required
                else "discovery"
                for k in state["quotes"]
            },
            conditions=[
                dict(
                    identity=k,
                    symbol=v["symbol"],
                    eligible=v["eligible"].isoformat(),
                    expires=v["expires"].isoformat(),
                    trigger=v["trigger"],
                )
                for k, v in self.conditions.items()
            ],
            requests=diagnostics,
            queue_age_seconds=self.inbox.snapshot()[2],
        )

    def _event(self, identity, kind, now, **features):
        """每次仅冻结一份输入，队列证据随对应事件先持久化。"""
        health = self.market_health(now)
        evidence, self.evidence = self.evidence, []
        self.heartbeat = now + timedelta(seconds=5)
        self.last_input = now
        self.urgent = False
        return dict(
            event_id=identity,
            decision=dict(
                signal_at=now,
                available_at=now,
                input_version=self.lineage["revision"],
                features=dict(
                    event_kind=kind,
                    quote_symbols=[self.instruments[k].symbol for k in health["valid"]],
                    market_health=health,
                    source_evidence=evidence,
                    **features,
                ),
            ),
        )

    def _minute(self, now):
        """按起点集合齐即交付，缺项等待至声明的截止点。"""
        end = self.through + MINUTE
        if end > self.closed or now < end:
            return None
        stamp = end.isoformat()
        expected = set(self.state["expected"][stamp])
        batch = self.pending_bars.get(stamp, {})
        missing = sorted(expected - batch.keys())
        deadline = end + self.wait
        if missing and now < deadline:
            return None
        receipts = self.receipts.pop(stamp, {})
        members = expected & batch.keys()
        sealed_at, confirmed = self.sealed.pop(stamp, (now, sorted(members)))
        if confirmed != sorted(members):
            raise ValueError("封存后的分钟成员变化")
        earliest = (
            deadline
            if missing
            else max(
                (datetime.fromisoformat(receipts[k]["received_at"]) for k in members),
                default=end,
            )
        )
        if earliest > now:
            raise ValueError("行情交付时钟早于收齐时刻")
        self.pending_bars.pop(stamp, None)
        self.state["expected"].pop(stamp)
        self.through = end
        self.state["through"] = stamp
        frozen = self.state["subscriptions"][stamp]
        targets = set(frozen.get("targets", expected))
        active = set(frozen.get("active", expected))
        self.state["minute"] = dict(
            targets=sorted(targets),
            active=sorted(active),
            not_subscribed=sorted(targets - active),
            partial_start=sorted((active & targets) - expected),
            timed_out=missing if now >= deadline else [],
            ended_at=stamp,
            expected=sorted(expected),
            effective_from=(end - MINUTE).isoformat(),
            symbols={k: self.instruments[k].symbol for k in sorted(expected)},
            received=sorted(expected & batch.keys()),
            missing=missing,
            deadline=deadline.isoformat(),
            ready_at=sealed_at.isoformat(),
            delivered_at=now.isoformat(),
            earliest_at=earliest.isoformat(),
            status="empty"
            if not expected
            else "absent"
            if not members
            else "partial"
            if missing
            else "complete",
            subscriptions=self.state["subscriptions"].pop(stamp),
            receipts={k: receipts[k] for k in sorted(members)},
            processed=self.inbox.boundary()[1],
        )
        extra = batch.keys() - expected
        self.late.extend(batch[k] for k in sorted(extra))
        return self._event(
            "minute:" + stamp,
            "minute",
            now,
            ended_at=stamp,
            bars=[batch[k] for k in sorted(expected & batch.keys())],
        )

    def after_decision(self, now):
        """组合已提交，立即检查新用途，先争取关键席再返回账户观察。"""
        self._freeze_minutes(now)
        self._find_gaps()
        previous = self.state["protected"]
        signature = tuple(self.conditions)
        self._schedule(now)
        if signature != self.signature or set(previous) != set(self.state["protected"]):
            self.urgent = True
        self.signature = signature
        self._apply(now)
        self.condition_checks = self.take_checks()
        seen = set(self.state["seen_conditions"])
        for check in self.condition_checks:
            key = check["identity"]
            if check["observed_at"]:
                seen.add(key)
            if check["status"] == "expired":
                check["status"] = (
                    "expired_observed" if key in seen else "expired_no_quote"
                )
        self.state["seen_conditions"] = sorted(seen.intersection(self.conditions))

    def next_deadline(self, now):
        """无行情时也推进到期、分钟上界、限速和独立巡查。"""
        deadlines = [
            self.heartbeat,
            datetime.fromisoformat(self.state["last_rotation"]) + self.interval,
        ]
        if not self.state["close_emitted"]:
            deadlines.append(
                datetime.fromisoformat(self.state["close_retry"])
                if self.state.get("close_retry")
                else self.closed + self.close_wait
            )
        if self.through < self.closed:
            deadlines.append(self.through + MINUTE + self.wait)
        for row in self.conditions.values():
            deadlines.extend(t for t in (row["eligible"], row["expires"]) if t > now)
        if self.provider.next_change is not None:
            deadlines.append(
                now
                + timedelta(
                    seconds=max(0, self.provider.next_change - time.monotonic())
                )
            )
        return min(deadlines)

    def poll_inputs(self, now):
        """先读取现有行情，再推进当前时点，最后才收割独立历史回执。"""
        if self.provider is None:
            raise ValueError("行情资源未绑定")
        if now.astimezone(self.timezone).date().isoformat() != self.lineage["session"]:
            raise ValueError("日包跨日失效，需新发布及明确授权")
        self.provider.poll_health(quote_age=self.quote_age, minute_age=120)
        self._freeze_minutes(now)
        # 上次账户等待可能只消费过一部分。仅固定本次进入前的前缀。
        self.prefix, _, urgent = self.inbox.boundary()
        while self.prefix is not None:
            now = self._drain_events(now)
            # 本页已齐仍须核对接收边界内的修订、断线及后续页。新到消息留给下一轮。
            if self.inbox.boundary()[2] != urgent:
                return []
        self._freeze_minutes(now)
        if not self.state["booted"]:
            self.state["booted"] = True
            inputs = self.open_features()
            return [
                self._event(
                    "preopen:" + self.lineage["revision"], "preopen", now, inputs=inputs
                )
            ]
        if any(
            self.last_input < t <= now
            for row in self.conditions.values()
            for t in (row["eligible"], row["expires"])
        ):
            self.urgent = True
        minute = self._minute(now)
        if minute:
            return [minute]
        if now >= self.closed + self.close_wait and not self.state["close_emitted"]:
            due = self.state.get("close_retry")
            if not due or now >= datetime.fromisoformat(due):
                features = self.close_features()
                retry = bool(features.get("close_pending"))
                self.state["close_emitted"] = not retry
                if retry:
                    self.state["close_retry"] = (
                        now + timedelta(seconds=15)
                    ).isoformat()
                identity = "close:" + self.lineage["session"]
                if due:
                    identity += ":" + now.isoformat()
                return [self._event(identity, "close", now, **features)]
        if self.urgent and (
            not self.handoff
            or self.conditions
            or not self.gaps
            or now >= self.heartbeat
        ):
            return [self._event("quotes:" + now.isoformat(), "quote", now)]
        if now >= datetime.fromisoformat(self.state["last_rotation"]) + self.interval:
            self._schedule(now)
        self._apply(now)
        rows = [
            r
            for r in self.late
            if datetime.fromisoformat(r["ended_at"]) <= self.through
        ]
        if rows:
            self.late = [
                r
                for r in self.late
                if datetime.fromisoformat(r["ended_at"]) > self.through
            ]
            return [
                self._event(
                    "late:" + now.isoformat(),
                    "warmup",
                    now,
                    ended_at=self.through.isoformat(),
                    bars=rows,
                )
            ]
        history = self._history(now)
        if history:
            return [history]
        if self.urgent or now >= self.heartbeat:
            return [self._event("quotes:" + now.isoformat(), "quote", now)]
        return []

    def instrument_id(self, symbol):
        """同名异市场时必须由来源明确给出交易身份。"""
        matches = [
            key for key, item in self.instruments.items() if item.symbol == symbol
        ]
        if len(matches) != 1:
            raise ValueError("行情身份无法唯一确定")
        return matches[0]

    def dump_state(self):
        """只保存可恢复的进度，不继承上次连接的价格、在途请求或资格。"""
        from copy import deepcopy

        received, consumed, _ = self.inbox.boundary()
        return deepcopy(
            dict(
                schema=2,
                boundary=dict(
                    connection=self.connection, received=received, consumed=consumed
                ),
                receipts=self.receipts,
                evidence=self.evidence,
                input=dict(
                    self.state,
                    sealed={k: [t.isoformat(), v] for k, (t, v) in self.sealed.items()},
                ),
                filled_history=sorted(self.filled_history),
                bars=self.pending_bars,
                late=self.late,
                attempts=self.rotation.attempts,
            )
        )

    def load_state(self, state):
        """恢复应到集合和已交付边界，拒绝不能解释的旧检查点。"""
        from copy import deepcopy

        if not state:
            return
        if (
            set(state)
            != {
                "input",
                "filled_history",
                "bars",
                "late",
                "attempts",
                "schema",
                "boundary",
                "receipts",
                "evidence",
            }
            or state["schema"] != 2
        ):
            raise ValueError("输入检查点合同不符，需在交接前核对")
        data = deepcopy(state)
        self.filled_history = {tuple(v) for v in data["filled_history"]}
        self.state, self.pending_bars = data["input"], data["bars"]
        self.resume_boundary = data["boundary"]
        self.quotes.clear()
        self.live_bars.clear()
        self.inflight.clear()
        self.sent_at.clear()
        self.prefix = None
        self.sealed = {
            k: (datetime.fromisoformat(t), v)
            for k, (t, v) in self.state.pop("sealed", {}).items()
        }
        for stamp, (at, members) in self.sealed.items():
            expected = set(self.state["expected"][stamp])
            end = datetime.fromisoformat(stamp)
            if (
                members != sorted(expected & self.pending_bars.get(stamp, {}).keys())
                or at < end
                or (expected - set(members) and at < end + self.wait)
            ):
                raise ValueError("已封存分钟与接收凭证不一致")
        self.receipts = data["receipts"]
        self.evidence = data["evidence"]
        if (
            self.receipts.keys() != self.pending_bars.keys()
            or set(self.state["expected"]) != set(self.state["subscriptions"])
            or not 0
            <= self.resume_boundary["consumed"]
            <= self.resume_boundary["received"]
        ):
            raise ValueError("分钟恢复水位不一致")
        for i, (stamp, keys) in enumerate(sorted(self.state["expected"].items()), 1):
            if datetime.fromisoformat(stamp) != datetime.fromisoformat(
                self.state["through"]
            ) + i * MINUTE or keys != sorted(
                self.state["subscriptions"][stamp]["requests"]
            ):
                raise ValueError("分钟恢复名单不一致")
        seen = set()
        for stamp, batch in self.pending_bars.items():
            if (
                stamp not in self.state["expected"]
                or batch.keys() != self.receipts[stamp].keys()
            ):
                raise ValueError("分钟待交付证据不完整")
            for key, bar in batch.items():
                end = datetime.fromisoformat(stamp)
                meta = self.receipts[stamp][key]
                subscription = self.state["subscriptions"][stamp]
                seq = meta["sequence"]
                if (
                    not isinstance(seq, int)
                    or not 0 < seq <= self.resume_boundary["consumed"]
                    or seq in seen
                    or meta["connection"] != self.resume_boundary["connection"]
                    or meta["connection"] != subscription["connection"]
                    or (
                        meta["request"] is not None
                        and key in subscription["requests"]
                        and subscription["requests"][key] != meta["request"]
                    )
                ):
                    raise ValueError("分钟恢复序号或请求身份错误")
                seen.add(seq)
                if (
                    bar["instrument_id"] != key
                    or datetime.fromisoformat(bar["ended_at"]) != end
                    or not end
                    <= datetime.fromisoformat(meta["received_at"])
                    == datetime.fromisoformat(bar["received_at"])
                    < end + self.wait
                ):
                    raise ValueError("分钟接收与恢复证据不符")
        self.late = data["late"]
        self.rotation = QuoteRotation(self.config.quote_rotation)
        self.rotation.attempts = data["attempts"]

    def decision_snapshot(self, features, clock):
        """账户刷新完成后只取一次同代双边，价格及排除原因来自同一水位。"""
        health = features["market_health"]
        at, quotes, proof = self.provider.decision_quotes(
            health["allocated"], clock, self.quote_age
        )
        if (
            self.connection != proof["connection"]
            or health["connection"] != self.connection
        ):
            raise ConnectionError("行情连接已切换，须重新确认发布")
        valid = [k for k, v in proof["items"].items() if v["reason"] is None]
        if {self.instruments[k].symbol for k in valid} != set(quotes):
            raise ValueError("报价及其请求证据不一致")
        missing = sorted(set(health["required"]) - set(valid))
        health = dict(
            health,
            valid=valid,
            missing=missing,
            decision_snapshot=proof,
            funding_missing=bool(set(self.funding) & set(missing)),
        )
        return (
            at,
            quotes,
            dict(features, market_health=health, quote_symbols=list(quotes)),
        )
