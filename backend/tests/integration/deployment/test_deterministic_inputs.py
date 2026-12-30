"""截止、队列边界及账户变化的匿名端到端输入断言。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from qrs.data.instruments.market_data_contracts import MarketDataConfig, MarketMinute
from qrs.data.instruments.quote_schedule import QuoteRotationConfig
from qrs.deployment.runtime.events_loop import continuous_events
from qrs.deployment.runtime.market_inputs import ScheduledMarketInputs

OPEN = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
END = OPEN + timedelta(minutes=1)
KEYS = [f"X{i:02}.TEST" for i in range(40)]


class Inputs(ScheduledMarketInputs):
    """只声明观察需求和交易日，复用真实收件箱、交付和恢复。"""

    conditions = {}
    funding_checks = []
    committed_minutes = {}

    def _requirements(self, now):
        """全部连续观察，不依赖报价。"""
        return set(), []

    def _targets(self):
        """匿名默认顺序。"""
        return dict.fromkeys(KEYS, (10, 0.01))

    def close_features(self):
        """结束回执不依赖新数据。"""
        return {}

    def take_checks(self):
        """没有条件检查。"""
        return []


def sample():
    """构造交易时段中的完整订阅。"""
    cfg = MarketDataConfig(
        provider="ibkr",
        feed="realtime",
        max_symbols=40,
        validation_scope="strategy",
        minute_delivery_wait_seconds=8,
        quote_rotation=QuoteRotationConfig(
            slots=20, exploration=4, first_sweep=16, interval_seconds=60
        ),
    )
    h = Inputs(None, config=cfg, timezone="UTC", fixed=(), funding=(), quote_age=10)
    h.opened = h.through = h.next_start = h.last_input = OPEN
    h.closed = h.heartbeat = OPEN + timedelta(hours=1)
    h.lineage = dict(session=OPEN.date().isoformat(), revision="anonymous")
    h.defaults = h._targets()
    h.instruments = {k: NS(symbol=k.split(".")[0]) for k in KEYS}
    h.provider = Mock(next_change=None, connection_id=h.connection)
    h.provider.subscription_diagnostics.return_value = []
    h.provider.poll_history.return_value = None
    h.state.update(booted=True, through=OPEN.isoformat())
    h._schedule(OPEN, initial=True)
    h.live_bars = {k: i + 1 for i, k in enumerate(KEYS)}
    h._freeze_minutes(OPEN)
    return h


def bar(key, delay=6):
    """可回放的已接收分钟。"""
    return MarketMinute(
        instrument_id=key,
        started_at=OPEN,
        ended_at=END,
        received_at=END + timedelta(seconds=delay),
        open=10,
        close=10,
        high=10,
        low=10,
        volume=1,
        turnover=10,
        transactions=1,
        provider="ibkr",
        feed="realtime",
        coverage="broker_entitled",
    )


def drive(h, now):
    """每次可只处理有限批，禁止未处理完毕就宣布缺项。"""
    for _ in range(12):
        events = h.poll_inputs(now)
        if events:
            (event,) = events
            assert event["event_id"] == "minute:" + END.isoformat()
            return [v["instrument_id"] for v in event["decision"]["features"]["bars"]]
    pytest.fail("在有限的有序输入上没有交付")


@pytest.mark.parametrize("delay", [7.999999, 8, 8.000001, 9])
@pytest.mark.parametrize("consumer", [8, 10])
def test_cutoff(delay, consumer):
    """同一接收事实与消费时钟无关。"""
    h = sample()
    for k in KEYS[:-1]:
        h.inbox.put_nowait(("bar", bar(k)))
    last = ("bar", bar(KEYS[-1], delay))
    if consumer >= delay:
        h.inbox.put_nowait(last)
    rows = drive(h, END + timedelta(seconds=consumer))
    if consumer < delay:
        h.inbox.put_nowait(last)
        h.receive_pending(END + timedelta(seconds=10))
    assert rows == (KEYS if delay < 8 else KEYS[:-1])
    assert len(h.late) == int(delay >= 8)


@pytest.mark.parametrize("count", [64, 65, 512, 513, 2050])
def test_queue_position(count):
    """穿插无关回报不能使最后一只准时分钟丢失。"""
    h = sample()
    for key in KEYS[:-1]:
        h.inbox.put_nowait(("bar", bar(key)))
    for n in range(count - 40):
        h.inbox.put_nowait(("market_bar_components", dict(sequence=n)))
    h.inbox.put_nowait(("bar", bar(KEYS[-1])))
    assert drive(h, END + timedelta(seconds=8)) == KEYS


def session_at(clock):
    """只用原生选择器，不连接券商。"""
    return NS(
        manifest=NS(
            observation=NS(poll_seconds=10),
            execution_policy=NS(authorization_expires_at=None),
            deployment_id="test",
        ),
        clock=clock,
        kill_switch=NS(status=lambda: NS(state="armed")),
        registry=NS(permits_submission=lambda *a: True),
    )


def test_account_storm():
    """不等待账户通知停止，就交付已齐分钟。"""
    h = sample()
    for key in KEYS:
        h.inbox.put_nowait(("bar", bar(key)))
    now = END + timedelta(seconds=6)
    gen = continuous_events(h, session_at(NS(now=lambda: now)))
    ids = []
    for _ in range(20):
        h.inbox.wake(account=True)
        ids.append(next(gen).event_id)
        now += timedelta(milliseconds=500)
    assert ids.count("minute:" + END.isoformat()) == 1 and ids[1].startswith("minute:")


def test_live_boundary_and_recovery():
    """使用接收入口的时钟和真实请求。恢复后先核验同一批证据再交付。"""
    h = sample()
    now = END + timedelta(seconds=7, microseconds=999999)
    h.inbox.clock = NS(now=lambda: now)
    for k in KEYS:
        h.inbox.put_bar(bar(k, 0), h.live_bars[k], h.connection)
    h.receive_pending(now)
    state = h.dump_state()
    restored = sample()
    restored.load_state(state)
    assert drive(restored, END + timedelta(seconds=9)) == KEYS
    proof = restored.state["minute"]
    assert proof["earliest_at"] == now.isoformat()
    assert [p["sequence"] for p in proof["receipts"].values()] == list(range(1, 41))
    assert (
        restored.connection != proof["subscriptions"]["connection"]
        and not restored.quotes
    )
    for col, bad in [("sequence", 2), ("connection", "other"), ("request", 999)]:
        damaged = h.dump_state()
        damaged["receipts"][END.isoformat()][KEYS[0]][col] = bad
        with pytest.raises(ValueError, match="身份"):
            sample().load_state(damaged)


def test_no_arrivals_old_request_and_duplicate():
    """旧请求和整批恰在边界到达都不能填入，缺失只结算一次。"""
    h = sample()
    now = END + timedelta(seconds=6)
    h.inbox.clock = NS(now=lambda: now)
    h.inbox.put_bar(bar(KEYS[0]), 1, "previous")
    h.inbox.put_bar(bar(KEYS[1]), 99, h.connection)
    now += timedelta(seconds=2)
    for k in KEYS:
        h.inbox.put_bar(bar(k, 0), h.live_bars[k], h.connection)
    assert drive(h, now) == []
    assert h.state["minute"]["missing"] == KEYS and len(h.late) == 40
    assert not h._minute(now)
    assert h.state["minute"]["status"] == "absent"


def test_overflow_and_clock_regression():
    """失去接收凭证后禁止发布。"""
    from queue import Full

    from qrs.deployment.runtime.input_resources import MarketInbox

    now = END
    inbox = MarketInbox(1, clock=NS(now=lambda: now))
    inbox.put_nowait(("quote", None))
    with pytest.raises(Full):
        inbox.put_nowait(("quote", None))
    with pytest.raises(BufferError):
        inbox.boundary()
    inbox = MarketInbox(2, clock=NS(now=lambda: now))
    inbox.put_nowait(("quote", None))
    now = OPEN
    with pytest.raises(ValueError, match="倒退"):
        inbox.put_nowait(("quote", None))
    with pytest.raises(BufferError):
        inbox.boundary()


@pytest.mark.parametrize(
    "reason",
    ["valuation", "position", "balance", "order", "fill", "protection", "unknown"],
)
def test_account_observation_coverage(reason):
    """完整观察能覆盖稳定普通变更。强制责任不能被确认吞掉。"""
    h = sample()
    now = END + timedelta(seconds=6)
    for k in KEYS:
        h.inbox.put_nowait(("bar", bar(k)))
    h.inbox.wake(account=True, reason=reason)
    old = h.inbox.account_state()
    h.inbox.wake(account=True, reason=reason)
    assert not h.inbox.confirm_observation(old)
    assert h.inbox.confirm_observation(h.inbox.account_state())
    pending = iter([False, True])
    stream = continuous_events(
        h, session_at(NS(now=lambda: now)), observations=[lambda: next(pending)]
    )
    first = next(stream).event_id
    if reason in {"valuation", "position", "balance"}:
        assert first.startswith("minute:")
    else:
        assert first.startswith("account-") and next(stream).event_id.startswith(
            "minute:"
        )


def test_duplicate_revision_after_page():
    """消费分片不得掩盖冲突，停止后续策略动作。"""
    h = sample()
    for k in KEYS:
        h.inbox.put_nowait(("bar", bar(k)))
    for i in range(512 - len(KEYS)):
        h.inbox.put_nowait(("market_bar_components", {"index": i}))
    h.inbox.put_nowait(("bar", bar(KEYS[0]).model_copy(update={"turnover": 30})))
    with pytest.raises(ValueError, match="冲突"):
        h.poll_inputs(END + timedelta(seconds=9))


def test_during_collection():
    """读账户时接收截止前的完整批次，截止后的成员只能预热。"""
    h = sample()
    now = END + timedelta(seconds=6)
    h.inbox.clock = NS(now=lambda: now)
    for key in KEYS[:-1]:
        h.inbox.put_bar(bar(key), h.live_bars[key], h.connection)
    pending = [True, True, False]

    def advance():
        """保持通知并在最后一页到达前跨过截止。"""
        nonlocal now
        if len(pending) == 2:
            now = END + timedelta(seconds=8)
            key = KEYS[-1]
            h.inbox.put_bar(bar(key), h.live_bars[key], h.connection)
        h.inbox.wake(account=True, reason="valuation")
        return not pending.pop(0)

    stream = continuous_events(
        h, session_at(NS(now=lambda: now)), observations=[advance]
    )
    event = next(stream)
    assert event.event_id == "minute:" + END.isoformat()
    assert h.state["minute"]["missing"] == KEYS[-1:]
    assert len(h.late) == 1 and len(h.state["minute"]["receipts"]) == 39


def test_quote_window():
    """换订不跨请求拼接，两次观测之间按较早侧剩余有效期截断。"""
    from qrs.deployment.observation.market_health import quote_coverage

    rows = []
    for step, req, sent, valid in [
        (0, 1, 0, 0),
        (5, 1, 0, 0),
        (15, 1, 0, 12),
        (20, 2, 18, 20),
        (25, 2, 18, 20),
    ]:

        def stamp(seconds):
            """同一时区的原始回调时间。"""
            return (OPEN + timedelta(seconds=seconds)).isoformat()

        rows.append(
            dict(
                connection="a",
                session_open=stamp(0),
                at=stamp(step),
                valid=["AAA"],
                requests=[
                    dict(
                        instrument_id="AAA",
                        kind="quote",
                        request=req,
                        sent_at=stamp(sent),
                        health=dict(state="live", last_valid_at=stamp(valid)),
                    )
                ],
            )
        )
    report = quote_coverage(
        rows, "AAA", OPEN + timedelta(seconds=25), seconds=25, max_age=10
    )
    assert report["paired_valid_seconds"] == 15 and report["unknown_seconds"] == 10
    assert report["longest_unverified_seconds"] == 10
    assert report["first_seen_seconds"] == [0, 2]
    rows[-1]["connection"] = "b"
    assert (
        quote_coverage(
            rows, "AAA", OPEN + timedelta(seconds=25), seconds=25, max_age=10
        )["unknown_seconds"]
        == 25
    )


def test_readiness_keeps_first_warning(tmp_path):
    """首次告警与当前结论分离。过期或换发布不能沿用已恢复判断。"""
    from qrs.deployment.query.readiness import payment_check
    from qrs.io import write_json

    initial = OPEN - timedelta(seconds=75)
    later = initial + timedelta(seconds=18)
    first = dict(
        at=initial.isoformat(),
        reasons=["late"],
        advisory_only=True,
        session_open=OPEN.isoformat(),
        release="a",
    )
    assert payment_check(tmp_path, OPEN, later, "a") is None
    write_json(tmp_path / "preopen-payment-warning.json", first)
    assert payment_check(tmp_path, OPEN, later, "a")["state"] == "unknown"
    limit = (later + timedelta(seconds=10)).isoformat()
    current = dict(
        first,
        reasons=[],
        at=later.isoformat(),
        recovered_at=later.isoformat(),
        valid_until=limit,
        next_check=limit,
        private_amount=100,
    )
    write_json(tmp_path / "preopen-payment.json", current)
    report = payment_check(tmp_path, OPEN, later, "a")
    assert (
        report["state"] == "verified"
        and report["advisory"]
        and "private_amount" not in report
    )
    assert (
        report["recovered_at"] == later.isoformat()
        and report["first_at"] == initial.isoformat()
    )
    assert payment_check(tmp_path, OPEN, later, "b")["state"] == "unknown"
    assert (
        payment_check(tmp_path, OPEN, datetime.fromisoformat(limit), "a")["state"]
        == "stale"
    )


@pytest.mark.parametrize("complete", [True, False])
def test_collection_seals_before_account_returns(complete):
    """券商到第十二秒才返回。第六秒齐备和第八秒超时的封存点均保留。"""
    h = sample()
    now = END + timedelta(seconds=6)
    h.inbox.clock = NS(now=lambda: now)
    for key in KEYS if complete else KEYS[:-1]:
        h.inbox.put_bar(bar(key), h.live_bars[key], h.connection)
    if not complete:
        now = END + timedelta(seconds=8)
    h.receive_pending(now)
    saved = h.dump_state()
    assert saved["input"]["sealed"][END.isoformat()][0] == now.isoformat()
    if not complete:
        h.inbox.put_nowait(("bar", bar(KEYS[-1], 9)))
    when = END + timedelta(seconds=12)
    assert drive(h, when) == (KEYS if complete else KEYS[:-1])
    assert h.state["minute"]["ready_at"] == now.isoformat()
    assert h.state["minute"]["delivered_at"] == when.isoformat()


@pytest.mark.parametrize("missing", [False, True])
def test_rotation_retains_current_batch(missing):
    """目标发生变化时先保留本分钟原请求，下一批不得把已轮出的旧席再锁一分钟。"""
    h = sample()
    old, new = KEYS[-1], "NEW.TEST"
    h.instruments[new] = NS(symbol="NEW")
    h.state["continuous"][-1] = new
    h.provider.subscription_diagnostics.return_value = [
        dict(
            kind="five_second_bar", instrument_id=k, request=v, sent_at=OPEN.isoformat()
        )
        for k, v in h.live_bars.items()
    ]
    h._apply(OPEN + timedelta(seconds=30))
    sent = h.provider.advance_subscriptions.call_args.args[0]
    assert (
        len(sent) == 40
        and h.instruments[old] in sent
        and h.instruments[new] not in sent
    )
    for key in KEYS[:-1] if missing else KEYS:
        h.inbox.put_nowait(("bar", bar(key, 1)))
    assert not h._minute(END)
    now = END + timedelta(seconds=8 if missing else 1)
    assert drive(h, now) == (KEYS[:-1] if missing else KEYS)
    assert h.state["minute"]["timed_out"] == ([old] if missing else [])
    assert h.state["minute"]["effective_from"] == OPEN.isoformat()
    assert h.state["minute"]["symbols"] == {k: k.split(".")[0] for k in KEYS}
    h._apply(now)
    sent = h.provider.advance_subscriptions.call_args.args[0]
    assert (
        len(sent) == 40
        and h.instruments[new] in sent
        and h.instruments[old] not in sent
    )
    assert h.state["expected"][(END + timedelta(minutes=1)).isoformat()] == KEYS[:-1]


def test_execution_priority_during_slow_observation():
    """整户查询多次让出控制时，先处理新成交，完成前不发普通决策。"""
    h = sample()
    now = END + timedelta(seconds=2)
    h.inbox.clock = NS(now=lambda: now)
    log = []

    def collect():
        """第二轮查询前插入成交提醒。"""
        log.append("observe")
        if len(log) == 1:
            h.inbox.wake(account=True, reason="fill")
            return False
        return True

    stream = continuous_events(
        h,
        session_at(h.inbox.clock),
        observations=[collect],
        protect=lambda: log.append("protect"),
    )
    assert next(stream).event_id.startswith("account-")
    assert log == ["observe", "protect", "observe"]


@pytest.mark.parametrize("reason", ["fill", "order", "protection", "balance"])
def test_urgent_protection_before_next_input(reason):
    """原生逐笔优先于账户唤醒落盘。普通余额变化不能触发保护读取。"""
    h = sample()
    now = END + timedelta(seconds=2)
    h.inbox.clock = NS(now=lambda: now)
    log = []
    h.inbox.wake(account=True, reason=reason)
    stream = continuous_events(
        h, session_at(h.inbox.clock), protect=lambda: log.append("protect")
    )
    next(stream)
    assert log == ([] if reason == "balance" else ["protect"])


def test_protection_recheck_without_new_fill():
    """单次延迟只靠冻结重查时间唤醒，期间无第二条回报也能处理。"""
    h = sample()
    now = END + timedelta(seconds=2)
    h.inbox.clock = NS(now=lambda: now)
    log = []
    due = now + timedelta(milliseconds=250)

    def wait(sequence, timeout):
        """推进同一合成时钟。"""
        nonlocal now
        assert timeout > 0
        now += timedelta(seconds=timeout)

    def protect():
        """复核一次，之后不再唤醒。"""
        log.append(now)
        h.inbox.wake(account=True, reason="balance")

    h.inbox.wait = wait
    stream = continuous_events(
        h,
        session_at(h.inbox.clock),
        protect=protect,
        protection_deadline=lambda: due if not log else None,
    )
    next(stream)
    assert not log
    for _ in range(5):
        next(stream)
        if log:
            break
    assert log == [due]


def test_urgent_fill_during_pending_snapshot():
    """查询尚未归还连接时，先收成交和行情，普通事件等原请求完成。"""
    h = sample()
    now = END + timedelta(seconds=2)
    h.inbox.clock = NS(now=lambda: now)
    session = session_at(h.inbox.clock)
    log = []
    pending = True

    def wait(sequence, timeout):
        """模拟先收到逐笔，原请求稍后才解除收集状态。"""
        nonlocal pending, now
        assert pending
        log.append("snapshot_done")
        pending = False
        now += timedelta(seconds=timeout)

    h.inbox.wait = wait
    h.receive_pending = lambda stamp: log.append("market")
    session.broker = NS(account_snapshot_pending=lambda: pending)
    h.inbox.wake(account=True, reason="fill")
    stream = continuous_events(h, session, protect=lambda: log.append("protect"))
    assert next(stream).event_id.startswith("account-")
    assert log == ["protect", "market", "snapshot_done"]
