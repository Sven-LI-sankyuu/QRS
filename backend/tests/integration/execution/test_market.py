"""公开行情反例。使用独立合成时钟复现 MPWR 等待、订阅竞争和单合约缺报。"""

from datetime import timedelta

import pytest

from qrs.execution.contracts import OrderIntent, Quote
from qrs.execution.market import Capacity, Market, Minutes, reserve
from qrs.execution.release import Gateway
from qrs.io import read_json
from qrs.storage.locking import exclusive_lock

from .test_account import T, event, fill, opened, status


def gateway(**options):
    """四十根成交聚合加二十路报价。MPWR 初始排在最后。"""
    names = [f"S{i:02d}" for i in range(40)]
    return Gateway(
        **(
            dict(
                port=4003,
                client_id=21,
                contracts={s: i for i, s in enumerate([*names, "MPWR"], 1)},
                lines=60,
                bars=names,
            )
            | options
        )
    )


def install(book, now, urgent=()):
    """以真实分配规则记录灵活换订，保持连续线编号。"""
    target = book.wanted(now, urgent=urgent)
    request = max(book.requests, default=0)
    for key in list(book.lines):
        if key not in target:
            book.drop(book.lines[key].request, now)
    for key in target:
        if key not in book.lines:
            request += 1
            book.subscribe(key, request, now)
    assert len(book.lines) == len(target) and set(book.lines) == set(target)
    return book.requests.copy()


def test_prepare_rejects_starved_inputs_by_symbol():
    """固定需求可能永久挤掉触发证券，启动前指明全部缺口。"""
    g = gateway(lines=2, bars=["S00"])
    with pytest.raises(ValueError, match=r"报价.*S01.*S02.*S03.*S04"):
        g.coverage(
            bars=["S00"], fixed=["S01", "S02", "S03"], rotation=["S04"], quote_slots=4
        )
    with pytest.raises(ValueError, match=r"连续线.*S01.*S02"):
        g.coverage(
            bars=["S00", "S01", "S02"], fixed=[], rotation=["S00"], quote_slots=1
        )
    with pytest.raises(ValueError, match="缺少合约.*OTHER"):
        g.coverage(bars=["S00"], fixed=[], rotation=["OTHER"], quote_slots=1)
    with pytest.raises(ValueError, match=r"报价.*S00"):
        gateway(lines=2, bars=["S00"], priority=["MPWR"]).coverage(
            bars=["S00"], fixed=[], rotation=["S00"], quote_slots=1
        )
    report = g.coverage(bars=["S00"], fixed=[], rotation=["S00"], quote_slots=1)
    assert report["quote_slots"] == 1 and report["lines"] == 2


def test_rolling_capacity_is_separate_from_simultaneous_lines():
    """新增请求额度只计连续成交线。换订组需要自己的可周转席位。"""
    bars = [f"S{i:02d}" for i in range(40)]
    spec = dict(bars=bars, fixed=["MPWR"], rotation=bars, quote_slots=20)
    report = gateway(bar_limit=40).coverage(**spec)
    assert report["bar_limit"] == 40 and report["lines"] == 60
    with pytest.raises(ValueError, match="报价"):
        gateway(lines=59).coverage(**spec)
    with pytest.raises(ValueError, match="报价"):
        gateway().coverage(**(spec | dict(quote_slots=1)))
    with pytest.raises(ValueError, match="新增"):
        gateway(bar_limit=39)


def test_dynamic_watchlist_rotates_even_if_oversubscribed():
    """同优先级触发同时出现时保留有效占用时间，随后让等待最久者获得报价。"""
    book = Market(gateway(lines=3, bars=["S01"], priority=["MPWR"]), 10)
    pool = ["S00", "S01", "S02"]
    seen = []
    request = 0
    for t in (0, 1, 5, 6, 10, 11, 15, 16):
        target = book.wanted(t, watch=pool)
        assert target[:2] == [("bar", "S01"), ("quote", "MPWR")]
        for key in list(book.lines):
            if key not in target:
                book.drop(book.lines[key].request, t)
        for key in target:
            if key not in book.lines:
                request += 1
                book.subscribe(key, request, t)
        seen.append(target[-1][1])
    assert seen == ["S00", "S00", "S01", "S01", "S02", "S02", "S00", "S00"]
    assert book.wanted(16.1, urgent=["S03"], watch=pool)[1] == ("quote", "S03")


def test_mpwr_market_wait():
    """强制复现既有到达顺序，保护不等待策略，过期双边不能启动写出。"""
    a = opened(
        symbols=["MPWR"],
        max_order=2000,
        max_fraction=".5",
        daily_buy=2000,
        send_seconds=30,
    )
    q = Quote(symbol="MPWR", bid="1427.90", ask="1427.93", bid_at=T, ask_at=T)
    event(a, q)
    intent = OrderIntent(
        client_order_id="entry",
        symbol=q.symbol,
        quantity=1,
        side="buy",
        limit_price=q.ask,
        protect_at=1422,
        effective_at=T,
        expires_at=T + timedelta(seconds=30),
    )
    assert not a.propose(intent, epoch=a.epoch, release=a.release)
    a.flush()
    (buy,) = a.transport.sent
    base = T + timedelta(seconds=11)

    def at(t):
        """以可信成交为唯一时间原点。"""
        return base + timedelta(seconds=t)

    book = Market(gateway(), 10)
    start = install(book, 0)
    assert len(start) == 60 and ("quote", "MPWR") not in book.lines
    a.transport.now = at(0.977)
    a.mark()
    a.receive(status(buy, "filled", 1, at=base), arrived_at=base)
    a.receive(fill(buy, at=base), arrived_at=base)
    a.flush()
    key = ("alpha", "MPWR")
    lot = a.positions[key]
    assert a.at == at(0.977) and lot.gap_at == base and a.waiting[key] == "quote"
    new = install(book, 0.977, urgent=[lot.symbol])
    assert len(new) == 60 and len(set(start) & set(new)) == 59
    request = book.lines["quote", "MPWR"].request
    assert all(old == new[k] for k, old in start.items() if old[0] == "bar")
    a.transport.now = at(1.016)
    a.mark()
    a.checkpoint(owner="alpha", cursor=2, state={"filled": 1})
    a.flush()
    assert a.at == at(1.016) and a.feedback["alpha"].cursor == 2
    assert not book.price(request, "type", 1, at(1.1), 1.1)[1]
    for t in (1.3, 6, 11, 15, 20, 25, 29.170):
        # 券商只给新卖一，买一没有更新。新请求不带入旧买一。
        assert not book.price(request, "ask", "1427.90", at(t), t)[1]
        assert not book.price(request, "ask_size", 10, at(t), t)[1]
        event(a, at=at(t))
        assert a.waiting[key] == "quote" and len(a.transport.sent) == 1
    assert not book.price(request, "bid", "1427.87", at(29.171), 29.171)[1]
    symbol, fresh = book.price(request, "bid_size", 12, at(29.171), 29.171)
    event(a, fresh, at=at(29.171))
    assert symbol == "MPWR" and a.at == at(29.171)
    _, stop = a.transport.sent
    assert (stop.price, stop.quantity, stop.tif) == (1422, 1, "gtc")
    assert (
        stop.expires_at == at(30) and lot.gap_deadline == at(45) and lot.gap_at == base
    )
    assert a.amounts(*key) == (1, 0)
    event(a, status(stop, at=at(31.395)), at=at(31.395))
    assert a.amounts(*key) == (1, 1) and a.gaps[-1]["since"] == base
    assert (a.gaps[-1]["at"] - base).total_seconds() == 31.395 and not a.gaps[-1][
        "late"
    ]


@pytest.mark.parametrize("lost", [1, 2])
def test_reserved_priority_recovery(lost):
    """常驻线路退避期间照常轮换，恢复时无需先逐出一个普通报价。"""
    fixed = ("S00", "S01")
    book = Market(gateway(priority=fixed), 10)
    install(book, 0)
    for symbol in fixed[:lost]:
        book.drop(book.lines["quote", symbol].request, 0, failed=True)
    install(book, 1, urgent=fixed)
    assert len(book.lines) == 60 - lost
    rotating = {s for kind, s in book.lines if kind == "quote" and s not in fixed}
    assert len(rotating) == 18
    install(book, 2)
    assert len(book.lines) == 60 and all(
        ("quote", s) in book.lines for s in (*fixed, *rotating)
    )


def test_unavailable_priority_preserves_urgent_quote():
    """缺价的常驻标的也在等待保护时，仍优先解决其他能拿到报价的风险。"""
    book = Market(gateway(lines=41, priority=["S00"]), 10)
    install(book, 0)
    book.drop(book.lines["quote", "S00"].request, 0, failed=True)
    assert ("quote", "MPWR") in book.wanted(1, urgent=["S00", "MPWR"])
    assert ("quote", "MPWR") in book.wanted(1, held=["S00", "MPWR"])
    assert not [s for k, s in book.wanted(1, watch=["MPWR"]) if k == "quote"]


def test_subscription_conflict_and_recovery():
    """冲突席位可释放。旧编号失效，另一合约继续用同一条实时连接。"""
    book = Market(gateway(), 10)
    install(book, 0)
    key = ("quote", "S00")
    other = book.lines["quote", "S01"].request
    now = 0
    for failure, wait in enumerate((2, 4, None), 1):
        request = book.lines[key].request
        assert book.drop(request, now, failed=True) == key
        assert book.price(request, "bid", 100, T, now) is None
        assert key not in book.wanted(now, urgent=[key[1]])
        assert book.failures[key] == failure
        if wait:
            assert key not in book.wanted(now + wait - 0.001, urgent=[key[1]])
            now += wait
            install(book, now, urgent=["S00", "S01"])
    assert key not in book.wanted(999, urgent=["S00"])
    assert book.price(other, "type", 1, T, now) == ("S01", None)
    assert book.price(other, "bid", 42, T, now) == ("S01", None)
    assert book.price(other, "bid_size", 20, T, now) == ("S01", None)
    assert book.price(other, "ask", 43, T, now) == ("S01", None)
    assert book.price(other, "ask_size", 21, T, now)[1].bid == 42
    assert book.price(other, "ask", 44, T + timedelta(seconds=11), now + 11) == (
        "S01",
        None,
    )
    assert "S01" not in book.quotes and other in set(book.stalled(now + 11))


@pytest.mark.parametrize("kind", ["quote", "bar"])
def test_silent_stream_has_budget(kind):
    """一次连续静默的探测有界，切换需求、保护优先及同连接重配都不补回次数。"""
    from qrs.execution.market import SILENT_PROBES

    book = Market(gateway(), 10)
    key = (kind, "S00")
    now = 0
    for request in range(1, SILENT_PROBES + 4):
        book.subscribe(key, request, now)
        book.drop(request, now, silent=True)
        now += 60
    book.configure(gateway(), 10)
    assert key not in book.wanted(now + 86400, urgent=["S00"])
    assert book.retry[key] == float("inf")


def test_gateway_lease_and_pacing(tmp_path):
    """同一网关多个实际客户号互斥。按请求数和总线路分别核对。"""
    g = gateway()
    other = gateway(client_id=22)
    with exclusive_lock(tmp_path / "client-21.lock"):
        reserve(tmp_path, g, 60, 40, now=700)
        with pytest.raises(Capacity, match="market_lines"):
            reserve(tmp_path, other, 1, now=701)
        reserve(tmp_path, g, 59, now=701)
        reserve(tmp_path, other, 1, now=701)
        data = read_json(tmp_path / "market-subscription-quota.json")
        assert (
            data["allocations"] == {"21": 59, "22": 1} and len(data["requests"]) == 40
        )
    reserve(tmp_path, other, 60, 20, now=702)
    with pytest.raises(Capacity, match="bar_pacing") as caught:
        reserve(tmp_path, other, 60, 1, now=703)
    assert caught.value.delay == 598
    reserve(tmp_path, other, 60, 40, now=1301)
    data = read_json(tmp_path / "market-subscription-quota.json")
    assert len(data["requests"]) == 60 and data["allocations"] == {"22": 60}


def test_gap_only_one_symbol():
    """一只股票少一片，其他三十九只仍交付，历史迟到保留缺失。"""
    book = Minutes()
    symbols = gateway().bars
    t = int(T.timestamp())
    for s in symbols:
        for n in range(0, 60, 5):
            if n == 15 and s == "S00":
                continue
            row = dict(
                time=t + n,
                open=90 + n,
                high=95 + n,
                low=89 + n,
                close=91 + n,
                volume=10 + n,
            )
            at = T + timedelta(seconds=n + 5)
            assert book.receive(s, row, at) == "received"
            assert book.receive(s, row, at) == "duplicate"
    with pytest.raises(ValueError):
        book.receive("S01", dict(row, close=90), at)
    result = book.finish(T + timedelta(minutes=1), symbols)
    assert result["missing"] == {"S00": [15]} and len(result["received"]) == 39
    assert result["received"]["S01"] == dict(
        open=90, high=150, low=89, close=146, volume=450
    )
    assert book.receive("S00", dict(row, time=t + 15), at) == "late"
