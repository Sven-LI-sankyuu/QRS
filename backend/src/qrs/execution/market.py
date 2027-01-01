"""盈透行情席位。共享网关按实际连接分配，连续成交线、保护和轮询报价独立跟踪。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from time import time

from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock, locked

from .contracts import Quote

# 两次短退避后只允许每分钟一次静默探测。一次连续静默最多覆盖一昼夜。
SILENT_PROBES = 24 * 60
PROBE_SECONDS = 60
# 可在一个观察会话内覆盖美股常规六个半小时、盘前预热和末分钟确认。
MAX_WATCH_SECONDS = 8 * 3600


class Capacity(Exception):
    """本次资源尚不可用。其他合约和已生效订阅继续接收。"""

    def __init__(self, reason, delay):
        """给出下次可能取得配额的最早时间。"""
        super().__init__(reason)
        self.delay = delay


def _occupancy(path, now, current=None):
    """只计算尚在窗口的新增请求和仍持有客户锁的订阅。退出只会释放同时线路。"""
    prior = read_json(path) if path.exists() else dict(requests=[], allocations={})
    active = sorted(t for t in prior["requests"] if t > now - 601)
    if active and active[-1] > now:
        raise ValueError("网关配额时钟倒退")
    used = {}
    for client, n in prior["allocations"].items():
        if not client.isdecimal() or type(n) is not int or n < 0:
            raise ValueError("未知行情席位登记")
        if client != current and n and locked(path.parent / f"client-{client}.lock"):
            used[client] = n
    return active, used


def availability(r, g, *, now=None):
    """准备时只读盘点两端客户号、行情流和配额。按本发布全部拟订线路计数。"""
    now = time() if now is None else now
    conflicts = []
    if locked(r.quota / f"client-{g.client_id}.lock"):
        conflicts.append("client")
    if not g.market_only and locked(r.quota / "account-subscription.lock"):
        conflicts.append("account_subscription")
    if g.quotes == "alpaca_iex":
        if locked(r.market_quota / "stream.lock"):
            conflicts.append("stock_stream")
        return dict(
            conflicts=conflicts,
            source=g.quotes,
            stream=g.iex_key_digest,
            symbols=list(g.contracts),
        )
    directory = r.market_quota if g.source else r.quota
    source = g.source or g
    if g.source and locked(directory / f"client-{source.client_id}.lock"):
        conflicts.append("market_client")
    path = directory / "market-subscription-quota.json"
    if locked(path.with_suffix(".lock")):
        conflicts.append("quota_update")
    active, used = _occupancy(path, now)
    bars = len(g.bars)
    lines = min(g.lines, bars + len(g.contracts))
    if sum(used.values()) + lines > g.lines:
        conflicts.append("market_lines")
    excess = len(active) + bars - g.bar_limit
    if excess > 0 and bars:
        conflicts.append("bar_pacing")
    return dict(
        conflicts=conflicts,
        source=g.quotes,
        client=source.client_id,
        allocations=used,
        requested=lines,
        lines_free=g.lines - sum(used.values()),
        bars=bars,
        bars_free=g.bar_limit - len(active),
        wait_seconds=active[excess - 1] + 601 - now if excess > 0 and bars else 0,
    )


def reserve(directory, gateway, total, new_bars=0, *, now=None, partial=False):
    """按实际线路占用登记。允许分批时只推迟超额的五秒线，返回获准数量和等待秒数。"""
    if not (0 <= new_bars <= total <= gateway.lines and new_bars <= gateway.bar_limit):
        raise ValueError("订阅数量超出登记上限")
    path = directory / "market-subscription-quota.json"
    current = str((gateway.source or gateway).client_id)
    with exclusive_lock(path.with_suffix(".lock")):
        now = time() if now is None else now
        active, used = _occupancy(path, now, current)
        delay = 0
        if new_bars and (excess := len(active) + new_bars - gateway.bar_limit) > 0:
            if not partial:
                raise Capacity("bar_pacing", active[excess - 1] + 601 - now)
            # 报价排在五秒线之前。持锁核减后，最早释放一个名额即可继续补订。
            held = min(excess, new_bars)
            new_bars -= held
            total -= held
            delay = active[excess - held] + 601 - now
        if total and sum(used.values()) + total > gateway.lines:
            raise Capacity("market_lines", 1)
        if total:
            used[current] = total
        atomic_json(path, dict(requests=active + [now] * new_bars, allocations=used))
        return new_bars, delay


@dataclass
class Line:
    """一个活动请求。每次新编号使用独立的两侧时间，停订即丢弃。"""

    request: int
    since: float
    realtime: bool = False
    bid: tuple | None = None
    ask: tuple | None = None
    valid: float | None = None

    def price(self, symbol, field, amount, at, age):
        """只有实时类型和两侧价格全部有效才可使用。数量变化不刷新价格时间。"""
        if field == "type":
            self.realtime = amount == 1
            if not self.realtime:
                self.bid = self.ask = None
        else:
            side = field.removesuffix("_size")
            if side not in {"bid", "ask"}:
                raise ValueError("未知报价字段")
            value = Decimal(str(amount)) if amount is not None else None
            previous = getattr(self, side)
            if previous and previous[1] > at:
                return None
            if field == side:
                # 官方解码器先报价格，随后才报同帧数量。旧数量不能证明新价有效。
                setattr(
                    self,
                    side,
                    (value, at, None)
                    if value is not None and value.is_finite() and value > 0
                    else None,
                )
            elif previous:
                if value is not None and value.is_finite() and value >= 1:
                    setattr(self, side, (previous[0], previous[1], int(value)))
                else:
                    setattr(self, side, None)
        if not (
            self.realtime
            and self.bid
            and self.ask
            and self.bid[2]
            and self.ask[2]
            and self.bid[0] <= self.ask[0]
        ):
            return None
        quote = Quote(
            symbol=symbol,
            bid=self.bid[0],
            ask=self.ask[0],
            bid_at=self.bid[1],
            ask_at=self.ask[1],
            bid_size=self.bid[2],
            ask_size=self.ask[2],
        )
        return quote if quote.fresh(at, age) else None


class Market:
    """确定下一组具体请求。按未受保仓、在途、常驻和最近一次分配排序。"""

    def __init__(self, gateway, age):
        """初始无订阅。线路实际建立、失效与释放须由网关明确回报。"""
        self.lines = {}
        self.requests = {}
        self.quotes = {}
        self.served = {}
        self.retry = {}
        self.failures = {}
        self.conflicts = {}
        self.silent = {}
        self.expedited = set()
        self.configure(gateway, age)

    def configure(self, gateway, age):
        """沿用同一连接的席位和退避。双边价格从本轮重新收齐。"""
        self.g = gateway
        self.age = age
        self.quotes.clear()
        for line in self.lines.values():
            line.bid = line.ask = None
        self.bars = tuple(("bar", k) for k in gateway.bars)
        self.symbols = tuple(gateway.contracts)

    def includes(self, key):
        """换日退订完成前的旧回调只认仍获准的合约和线路类别。"""
        return key in self.bars if key[0] == "bar" else key[1] in self.g.contracts

    def wanted(self, now, urgent=(), held=(), watch=()):
        """保护可立即替换普通报价。轮换时使用原始需求顺序，不影响连续线。"""

        def available(key):
            """失效席位在退避结束前不再分配。"""
            return self.retry.get(key, 0) <= now

        urgent = tuple(urgent)
        risk = tuple(dict.fromkeys((*urgent, *held)))
        if not self.g.contracts.keys() >= set(risk).union(watch):
            raise ValueError("行情需求超出合约映射")
        for symbol in urgent:
            key = ("quote", symbol)
            # 缺口只提前已有的分钟探测。三次竞争失败须先有同连接恢复证据。
            conflict = key in self.conflicts and self.failures[key] == 3
            if (
                (conflict or self.silent.get(key, 0) >= 3)
                and key not in self.expedited
                and 4 < self.retry[key] - now <= PROBE_SECONDS
            ):
                self.retry[key] = max(now, self.retry[key] - PROBE_SECONDS + 4)
                self.expedited.add(key)
        chosen = [k for k in self.bars if available(k)]
        # 保留连续线的回补空间。故障中的连续线不能挤占下一轮紧急报价。
        slots = self.g.lines - len(self.bars)
        locked = [
            k
            for (kind, k), s in self.lines.items()
            if kind == "quote"
            and k in self.g.contracts
            and now - s.since < self.g.rotation_seconds
        ]
        queue = sorted(self.symbols, key=lambda s: self.served.get(s, -1))
        focus = sorted(watch, key=lambda s: (s not in locked, self.served.get(s, -1)))
        # 能取得的保护与持仓报价优先。常驻报价退避时为其留位，恢复无需再等撤订。
        ready = [s for s in risk if available(("quote", s))]
        for symbol in dict.fromkeys(
            (*ready, *self.g.priority, *focus, *locked, *queue)
        ):
            key = ("quote", symbol)
            if available(key):
                chosen.append(key)
            elif symbol not in self.g.priority:
                continue
            slots -= 1
            if not slots:
                break
        return chosen

    def quote_room(self, wanted=None):
        """为连续线和退避中的常驻报价留位。分批轮换只补本轮实际空出的名额。"""
        occupied = sum(kind == "quote" for kind, _ in self.lines)
        capacity = self.g.lines - len(self.bars)
        if wanted is not None:
            capacity = min(capacity, sum(kind == "quote" for kind, _ in wanted))
        return max(0, capacity - occupied)

    def subscribe(self, key, request, now):
        """先登记请求身份再允许网关分发它的回调。"""
        kind, symbol = key
        if (
            key in self.lines
            or request in self.requests
            or len(self.lines) >= self.g.lines
            or (kind == "quote" and not self.quote_room())
            or symbol not in self.g.contracts
            or (kind != "quote" and key not in self.bars)
            or self.retry.get(key, 0) > now
        ):
            raise ValueError("重复、退避中或超出配额的订阅")
        self.requests[request] = key
        self.lines[key] = Line(request, now)
        if kind == "quote":
            self.served[symbol] = now

    def drop(self, request, now, *, failed=False, silent=False, competing=False):
        """明确错误最多短重试两次。只有连续的报价会话冲突可以等待同连接恢复证据。"""
        key = self.requests.pop(request)
        del self.lines[key]
        previous = self.conflicts.pop(key, None)
        probe = previous is not None and self.failures[key] == 3
        if key[0] == "quote":
            self.quotes.pop(key[1], None)
        if failed or silent or competing:
            total = self.failures[key] = self.failures.get(key, 0) + 1
            if (
                competing
                and key[0] == "quote"
                and (total == 1 or previous is not None)
                and not probe
            ):
                self.conflicts[key] = now
            quiet = self.silent.get(key, 0)
            if silent:
                n = self.silent[key] = quiet + 1
            else:
                n = total - quiet
            if n < 3:
                self.retry[key] = now + 2**n
            elif silent and n <= 2 + SILENT_PROBES:
                self.retry[key] = now + PROBE_SECONDS
            else:
                self.retry[key] = float("inf")
        if probe:
            # 探测未收齐自身双边即被撤下，静默或轮换也要耗尽本次机会。
            self.retry[key] = float("inf")
        return key

    def valid(self, key, now):
        """仅真有可用双边或成交线到达才恢复健康。"""
        self.lines[key].valid = now
        if self.conflicts and self.conflicts.pop(key, None) is not None:
            # 1102 沿用旧编号时会重置等待起点。跨合约重查只认真正分配新编号的时刻。
            subscribed = self.served[key[1]]
            for other, rejected in self.conflicts.items():
                if self.failures[other] == 3 and subscribed > rejected:
                    # 多路陆续恢复时保留已为保护提前的时刻。
                    self.retry[other] = min(self.retry[other], rejected + PROBE_SECONDS)
        self.retry.pop(key, None)
        self.failures.pop(key, None)
        self.silent.pop(key, None)
        self.expedited.discard(key)

    def price(self, request, field, value, at, now):
        """返回证券及最新有效双边。迟到的上轮编号不能更新当前报价。"""
        key = self.requests.get(request)
        if not key:
            return None
        kind, symbol = key
        if kind != "quote":
            raise ValueError("成交线收到非成交回调")
        line = self.lines[key]
        q = line.price(symbol, field, value, at, self.age)
        if q is None:
            self.quotes.pop(symbol, None)
            return symbol, None
        # 续订按两侧原价中较早的一侧计算。数量更新与单边变价不能推迟换订。
        elapsed = (at - min(q.bid_at, q.ask_at)).total_seconds()
        self.valid(key, now - max(0, elapsed))
        self.quotes[symbol] = q
        return symbol, q

    def stalled(self, now):
        """按最后一次有效回调发现局部断流，不以单边反复跳动续期。"""
        for key, line in tuple(self.lines.items()):
            limit = 15 if key[0] == "bar" else max(2, self.age)
            if now - (line.valid if line.valid is not None else line.since) >= limit:
                yield line.request


class Minutes:
    """聚合已结束的五秒成交。缺片、乱序与冲突可核对，只有完整十二片才给出分钟线。"""

    def __init__(self):
        """只保留尚未交付的分钟。"""
        self.parts = {}
        self.conflicts = set()
        self.closed = 0

    def receive(self, symbol, data, at):
        """历史补片与当前回调使用不同入口，实时报价不允许跨请求继承。"""
        t = data["time"]
        if type(t) is not int or t % 5 or at.timestamp() < t + 5:
            raise ValueError("五秒成交片段尚未结束或时间错误")
        if not (
            0
            < data["low"]
            <= min(data["open"], data["close"])
            <= max(data["open"], data["close"])
            <= data["high"]
            and data["volume"] >= 0
        ):
            raise ValueError("五秒成交价量不完整")
        if t < self.closed or at.timestamp() >= t // 60 * 60 + 63:
            return "late"
        if (symbol, t) in self.conflicts:
            return "conflict"
        minute = self.parts.setdefault(t // 60 * 60, {})
        bucket = minute.setdefault(symbol, {})
        if t in bucket:
            if bucket[t] != data:
                del bucket[t]
                self.conflicts.add((symbol, t))
                raise ValueError("同一五秒成交片段冲突")
            return "duplicate"
        bucket[t] = data
        return "received"

    def finish(self, end, expected):
        """按应到清单逐标的交付，单个标的缺片不改变其他标的。"""
        ts = int(end.timestamp())
        if (
            ts % 60
            or end.microsecond
            or ts <= self.closed
            or any(k < ts - 60 for k in self.parts)
        ):
            raise ValueError("分钟交付顺序错误")
        if len(set(expected)) != len(expected):
            raise ValueError("分钟需求重复")
        minute = self.parts.pop(ts - 60, {})
        self.closed = ts
        self.conflicts = {key for key in self.conflicts if key[1] >= ts}
        missing = {}
        bars = {}
        for symbol in expected:
            bucket = minute.get(symbol, {})
            gaps = [k for k in range(0, 60, 5) if ts - 60 + k not in bucket]
            if gaps:
                missing[symbol] = gaps
                continue
            rows = [bucket[t] for t in sorted(bucket)]
            bars[symbol] = dict(
                open=rows[0]["open"],
                close=rows[-1]["close"],
                high=max(r["high"] for r in rows),
                low=min(r["low"] for r in rows),
                volume=sum(r["volume"] for r in rows),
            )
        return dict(end=end, received=bars, missing=missing)


class MinuteArchive:
    """只收当日已结束的分钟。实时片段不足时，单独核回缺口，既有事实保持原样。"""

    def __init__(self, opened, symbols):
        """每个合约独立保留连续水位、成交量和首个缺口。"""
        self.opened = opened
        self.bars = {s: {} for s in symbols}
        self.through = dict.fromkeys(symbols, opened)
        self.volume = dict.fromkeys(symbols, Decimal(0))
        self.last_close = {}
        self.historical_minutes = dict.fromkeys(symbols, 0)

    def restore_minutes(self, prior, sources, contracts, through):
        """按到账先后恢复当日已采纳的分钟。只有收到结束标记的有效历史批次可以补空。"""
        if not prior or prior["start"] != self.opened.isoformat():
            return
        end = datetime.fromisoformat(prior["end"])
        if not self.opened < end <= through or end.second or end.microsecond:
            raise ValueError("原分钟截止时间超出本场已结束的区间")
        symbols = {s for s in self.bars if prior["contracts"].get(s) == contracts[s]}
        pending = {}
        for row in sources:
            kind = row["kind"]
            point = datetime.fromisoformat(str(row["end"]))
            if not self.opened < point <= end:
                raise ValueError("原分钟越过已提交区间")
            if kind == "minute":
                for s, bar in row["received"].items():
                    if s in symbols:
                        self.accept(s, point, bar)
                continue
            s, key = row["symbol"], row["request"]
            if s not in symbols:
                continue
            if kind == "history_request":
                if row["con_id"] != contracts[s]:
                    raise ValueError("原分钟回补合约不符")
                pending[key] = row, {}
                continue
            if key not in pending:
                raise ValueError("原分钟缺少回补请求")
            request, rows = pending[key]
            if s != request["symbol"]:
                raise ValueError("原分钟回补请求与标的不符")
            if kind == "history_bar":
                if (
                    not datetime.fromisoformat(str(request["start"]))
                    < point
                    <= datetime.fromisoformat(str(request["end"]))
                    or point in rows
                ):
                    raise ValueError("原分钟回补时间冲突")
                rows[point] = row["bar"]
                continue
            del pending[key]
            if (
                any(row[k] != request[k] for k in ("start", "end"))
                or len(rows) != row["received"]
            ):
                raise ValueError("原分钟回补范围或数量不符")
            used = 0
            if row["problem"] in (None, "missing"):
                used = sum(
                    self.accept(s, t, bar, historical=True) for t, bar in rows.items()
                )
            if used != row["used"]:
                raise ValueError("原分钟回补采纳数不符")
        for s in symbols & prior["complete"].keys():
            known = prior["complete"][s]
            counts = prior.get("historical_minutes")
            if (
                self.through[s] != end
                or self.volume[s] != Decimal(str(known["volume"]))
                or self.last_close[s] != known["close"]
                or counts is not None
                and self.historical_minutes[s] != counts.get(s)
            ):
                raise ValueError("原分钟与已提交的连续量价不符")

    def resume_close(self, prior, contracts, close):
        """收盘后重连仅承接已经核实的同日累计值，不能由累计值还原实时分钟。"""
        if not prior or prior["start"] != self.opened.isoformat():
            return
        end = datetime.fromisoformat(prior["end"])
        if not self.opened < end <= close or end.second or end.microsecond:
            raise ValueError("原有累计量的截止分钟无效")
        for s, bar in prior["complete"].items():
            if (
                s in self.through
                and prior["contracts"][s] == contracts[s]
                and s in prior.get("historical_minutes", {})
            ):
                self.through[s] = end
                self.volume[s] = Decimal(str(bar["volume"]))
                self.last_close[s] = bar["close"]
                self.historical_minutes[s] = prior["historical_minutes"][s]

    def accept(self, symbol, end, bar, *, historical=False):
        """后到的历史响应只能填空。成交量按连续前缀一次累计。"""
        if end <= self.opened or end.second or end.microsecond:
            raise ValueError("回补分钟越界")
        rows = self.bars[symbol]
        if end <= self.through[symbol] or end in rows:
            return False
        rows[end] = bar
        if historical:
            self.historical_minutes[symbol] += 1
        while (next_end := self.through[symbol] + timedelta(minutes=1)) in rows:
            self.through[symbol] = next_end
            self.last_close[symbol] = rows[next_end]["close"]
            self.volume[symbol] += Decimal(str(rows[next_end]["volume"]))
        return True

    def preceding(self, after, minute):
        """只给本次实收标的交付连续前缀。最新分钟始终来自实时流。"""
        end = datetime.fromisoformat(minute["end"])
        result = {}
        for symbol in minute["bars"].keys() & after.keys():
            cursor = after[symbol]
            if cursor < self.opened or cursor.second or cursor.microsecond:
                raise ValueError("请求的分钟水位错误")
            if self.through[symbol] < end:
                continue
            items = []
            while (cursor := cursor + timedelta(minutes=1)) < end:
                items.append(
                    dict(end=cursor.isoformat(), bar=self.bars[symbol][cursor])
                )
            if items:
                result[symbol] = items
        return result
