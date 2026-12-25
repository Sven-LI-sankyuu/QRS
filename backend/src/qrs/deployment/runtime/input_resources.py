"""持续部署输入的窄资源合同；不向工作区暴露发送、账户锁或内部券商连接。"""

from collections import deque
from datetime import UTC, datetime
from queue import Empty, Full, Queue
from time import monotonic


class MarketInputResources:
    """仅允许通过券商公开接口核验合约并建立只读行情流。"""

    def __init__(self, broker, symbols):
        """限制为已冻结标的，所需能力缺失时在绑定阶段明确失败。"""
        self._broker, self.symbols = broker, tuple(symbols)

    def latest_quote(self, symbol):
        """用账户原连接轮询已冻结标的，禁止以其他标的报价替代。"""
        if symbol not in self.symbols:
            raise PermissionError("行情标的越出发布范围")
        quote = self._broker.latest_quote(symbol)
        if quote.symbol != symbol:
            raise ValueError("行情返回标的与请求不符")
        return quote

    def instruments(self):
        """返回券商公开合同核验的完整证券映射。"""
        if not callable(getattr(self._broker, "subscription_instruments", None)):
            raise ValueError("券商未实现订阅证券核验合同")
        return self._broker.subscription_instruments(self.symbols)

    def open_stream(self, config, output):
        """委托适配器装配行情；连接及订阅所属资源仍由适配器关闭。"""
        if not callable(getattr(self._broker, "open_market_stream", None)):
            raise ValueError("券商未实现只读行情资源合同")
        return self._broker.open_market_stream(config, output)


class MarketInbox(Queue):
    """沿用行情队列的条件锁，合并唤醒，保留每条原始消息及账户变更序号。"""

    def __init__(self, maxsize, *, clock=None):
        """真实接收在锁内读时钟。历史输入显式保留原收到时间。"""
        if maxsize <= 0:
            raise ValueError("行情必须声明接收上限")
        super().__init__(maxsize)
        self.sequence = self.account = self.consumed = 0
        self.arrivals = deque()
        self.clock = clock
        self.last_received = None
        self.overflow = None
        self.changes = {}
        self.urgent_account = self.covered = 0
        self.received = 0

    def put(self, item, block=True, timeout=None):
        """溢出即使被上游捕获也不得继续签出完整性。"""
        try:
            super().put(item, block=block, timeout=timeout)
        except Full:
            with self.not_empty:
                self.overflow = (self.sequence, item[0])
                self.not_empty.notify_all()
            raise

    def put_bar(self, value, request, connection):
        """适配器提交完整分钟及不可转让的连接和请求身份。"""
        self.put_nowait(("bar", value, request, connection))

    def _put(self, item):
        """接收和分配序号原子完成，拒绝实时时钟倒退。"""
        at = self.clock.now() if self.clock else datetime.now(UTC)
        if at.utcoffset() is None or self.last_received and at < self.last_received:
            self.overflow = (self.sequence, "clock")
            raise ValueError("行情接收时钟无时区或倒退")
        self.last_received = at
        self.sequence += 1
        self.received += 1
        if len(item) == 4 and item[0] == "bar":
            kind, value, request, connection = item
            if at < value.ended_at:
                self.overflow = (self.sequence, "future_bar")
                raise ValueError("行情分钟尚未结束")
            item = (
                kind,
                value.model_copy(update={"received_at": at}),
                request,
                connection,
            )
        super()._put(item)
        self.arrivals.append((monotonic(), self.received, at))

    def _get(self):
        """只在移出同一条消息时前移水位。"""
        _, self.consumed, _ = self.arrivals.popleft()
        return super()._get()

    def boundary(self):
        """锁内固定待消费前缀。新到消息不能延长本轮。"""
        with self.mutex:
            if self.overflow:
                raise BufferError(f"行情接收中断，无法核实覆盖 {self.overflow}")
            return self.received, self.consumed, self.urgent_account

    def take(self, through):
        """返回一条水位内的消息、该连接接收序号及入队时刻。"""
        with self.not_full:
            if not self.arrivals or self.arrivals[0][1] > through:
                raise Empty
            _, seq, at = self.arrivals[0]
            item = self._get()
            self.not_full.notify()
            return item, seq, at

    def wake(self, *, account=False, reason="unknown"):
        """保留各类失效的最新序号。成交与委托原件仍由原生回报链逐笔持有。"""
        with self.not_empty:
            self.sequence += 1
            if account:
                self.account += 1
                self.changes[reason] = self.account
                if reason in ("order", "fill", "protection", "disconnect"):
                    self.urgent_account = self.account
            self.not_empty.notify_all()

    def account_state(self):
        """给观察、调度和核对同一序号，不暴露账户内容。"""
        with self.mutex:
            return dict(
                sequence=self.account,
                urgent=self.urgent_account,
                covered=self.covered,
                changes=dict(self.changes),
            )

    def confirm_observation(self, before):
        """仅稳定的整户观察可覆盖普通唤醒。未知、成交和委托必须另行核对。"""
        with self.mutex:
            if self.account != before["sequence"]:
                return False
            self.covered = self.account
            return True

    def snapshot(self):
        """返回等待凭证、账户变化和最老队列年龄。"""
        with self.not_empty:
            return (
                self.sequence,
                self.account,
                monotonic() - self.arrivals[0][0] if self.arrivals else 0,
            )

    def wait(self, sequence, seconds):
        """检查和休眠共用一把锁，处理期间新消息直接返回。"""
        with self.not_empty:
            self.not_empty.wait_for(
                lambda: self.sequence != sequence or self._qsize(), seconds
            )


def allocate_inputs(
    state,
    rotation,
    now,
    *,
    hard,
    soft,
    fixed,
    bars,
    defaults,
    targets,
    available,
    promotions,
    promotion_limit,
    due,
    interval,
):
    """固定需求先占位，容量冲突留在未服务集合。分钟晋级和报价轮换共享同一时钟。"""
    slots = rotation.config.slots
    previous = state["quotes"]
    mandatory = sorted(
        hard, key=lambda k: (k not in rotation.current, k not in previous, k)
    )
    priority = (
        mandatory
        + [k for k in soft if k not in hard][
            : max(0, slots - rotation.config.exploration - len(hard))
        ]
    )
    locked = hard | set(soft)
    selected = list(
        dict.fromkeys(
            [k for k in mandatory if k not in fixed]
            + soft
            + state["continuous"]
            + [k for k in defaults if k not in fixed]
        )
    )[:bars]
    if promotions:
        replaceable = [
            k for k in reversed(selected) if k not in locked and k in available
        ]
        eligible = [k for k in promotions if k not in selected and k not in locked]
        for key, victim in zip(eligible, replaceable[:promotion_limit], strict=False):
            selected.remove(victim)
            selected.append(key)
            state["continuous_changed_at"] = now.isoformat()
    if state["continuous_changed_at"] is None:
        state["continuous_changed_at"] = now.isoformat()
    if due:
        for key in mandatory:
            targets.setdefault(key, None)
        debt = [
            k
            for k in state["displaced"]
            if k in targets and k not in selected and k not in priority
        ]
        extra = debt[: max(0, slots - len(priority))]
        quotes = list(
            rotation.plan(
                targets,
                # 外围不足一轮时，空余报价席可巡查已有分钟的合格标的。
                bars=set(selected)
                if len(set(targets) - set(selected)) >= rotation.config.slots
                else set(),
                protected=set(priority[:slots] + extra),
                now=now.timestamp(),
            )
        )
        state["last_rotation"] = (
            now
            if not state["last_rotation"]
            else datetime.fromisoformat(state["last_rotation"])
            + interval
            * ((now - datetime.fromisoformat(state["last_rotation"])) // interval)
        ).isoformat()
        state["round_pending"] = True
    else:
        quotes = list(dict.fromkeys(priority + previous))[:slots]
        for key in previous:
            if (
                key not in quotes
                and key not in state["displaced"]
                and key not in state["protected"]
            ):
                state["displaced"].append(key)
    quotes = list(dict.fromkeys(priority[:slots] + quotes))[:slots]
    if (selected, quotes, priority) != (
        state["continuous"],
        previous,
        state["protected"],
    ):
        state["version"] += 1
        state["planned_at"] = now.isoformat()
    state.update(
        continuous=selected,
        quotes=quotes,
        protected=priority,
        hard=mandatory,
        unserved=sorted(locked - set(quotes)),
        overload=len(hard) > slots or len(hard.difference(fixed)) > bars,
    )
