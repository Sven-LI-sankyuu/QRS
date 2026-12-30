"""同票保护的条款、改量回读与停单边界。只使用内存中的盈透回调，无网关。"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from support.replay_fixtures import AT

from qrs.brokers.orders.intent import OrderIntent
from qrs.brokers.orders.working import WorkingInstructions


def stop(key, qty, *, target=None, price="12.22"):
    """新止损或者同一客户引用的修改。"""
    return OrderIntent(
        client_order_id=key,
        symbol="DEMO",
        side="sell",
        order_type="stop",
        reduce_only=True,
        time_in_force="gtc",
        quantity=qty,
        stop_price=price,
        effective_at=AT,
        expires_at=AT + timedelta(seconds=30),
        action="replace" if target else "submit",
        target_client_order_id=target,
    )


@pytest.mark.parametrize(
    "size,price,keep",
    [
        (83, "12.22", False),
        (183, "12.20", False),
        (200, "12.22", True),
        (183, "12.24", True),
    ],
)
def test_stop_pair(size, price, keep):
    """未发出的释放与后继卖单必须共同退休。补量和收紧触发价可保留。"""
    work = WorkingInstructions({})
    root = stop("root", 183)
    change = stop("change", size, target="root", price=price)
    sale = OrderIntent(
        client_order_id="exit",
        quantity=100,
        symbol="DEMO",
        side="sell",
        order_type="market",
        reduce_only=True,
        after_client_order_ids=("change",),
        effective_at=AT,
        expires_at=AT + timedelta(seconds=30),
    )
    work.add([root, change, sale])
    work.done["root"] = "11:7"
    work.current["11:7"] = "root"
    assert work.stop_pending() == ([change] if keep else [])
    assert WorkingInstructions(work.snapshot()).retired == (
        {"exit"} if keep else {"exit", "change"}
    )


@pytest.fixture
def venue():
    """只把客户端换成本机合成回调，保留正式适配器和条款解析。"""
    pytest.importorskip("vnpy_ib")
    from ibapi.contract import Contract
    from ibapi.order import Order

    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter

    adapter = IBKRBrokerAdapter(
        config=dict(
            environment="paper",
            host="127.0.0.1",
            port=1,
            client_id=11,
            account="DUFIXTURE",
        ),
        allow_orders=False,
    )
    session = adapter.session
    contract = Contract()
    contract.conId, contract.symbol, contract.secType, contract.currency = (
        1001,
        "DEMO",
        "STK",
        "USD",
    )
    order = Order()
    order.account, order.clientId, order.permId = session.account, 11, 999
    order.orderRef, order.action, order.orderType, order.tif = (
        "root",
        "SELL",
        "STP",
        "GTC",
    )
    session.register_submission(7, "root")

    def report(qty, status="Submitted", price=12.22):
        """只有这条回调同时携带新条款与受理状态。"""
        order.totalQuantity = Decimal(qty)
        order.auxPrice = price
        session.openOrder(7, contract, order, SimpleNamespace(status=status))
        return dict(session.open_orders["11:7"], remaining_quantity=qty)

    return adapter, report


@pytest.mark.parametrize(
    "old,new,price", [(7, 18, 12.22), (100, 183, 12.22), (100, 100, 12.24)]
)
def test_original_terms_do_not_confirm_modification(venue, old, new, price):
    """旧受理、重复状态和待撤均不能证明新条款有效。"""
    adapter, report = venue
    s = adapter.session
    report(old)
    s.orderStatus(7, "Submitted", 0, old, 0, 999, 0, 0, 11)
    report(new, "PendingSubmit", price)
    want = dict(
        statuses={"Submitted", "PreSubmitted"},
        timeout=0,
        quantity=new,
        stop_price=price,
    )
    for _ in range(2):
        with pytest.raises(TimeoutError):
            adapter.wait_for_order("11:7", **want)
        s.orderStatus(7, "Submitted", 0, old, 0, 999, 0, 0, 11)
    report(new, "PreSubmitted", price)
    assert adapter.wait_for_order("11:7", **want)["status"] == "PreSubmitted"
    s.orderStatus(7, "PendingCancel", 0, new, 0, 999, 0, 0, 11)
    s.orderStatus(7, "Submitted", 0, new, 0, 999, 0, 0, 11)
    with pytest.raises(TimeoutError):
        adapter.wait_for_order("11:7", **want)
    s.values.update(
        {
            "AccountReady:": "true",
            "NetLiquidation:USD": "10000",
            "AvailableFunds:USD": "9000",
        }
    )
    s.account_refreshing = True
    snapshot = s._snapshot_result(
        SimpleNamespace(request_id=s.execution_request, started=AT, required=set())
    )
    assert snapshot["open_orders"][0]["status"] == "PendingCancel"
    assert snapshot["open_orders"][0]["remaining_quantity"] == new


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "partial",
        "old",
        "pending",
        "missing",
        "other",
        "duplicate",
        "wrong_price",
        "short_history",
    ],
)
def test_recover_change(venue, case):
    """丢失响应后只认新的完整肯定证据，原票和缺行均不足以判定未发。"""
    from qrs.brokers.adapters.ibkr.order_evidence import confirmed_change

    _, report = venue
    old = report(100)
    request = (
        stop("new", 183)
        .to_broker_request(AT)
        .model_copy(update=dict(original_client_id="root", replaces_order_id="11:7"))
    )
    new = report(183, "PendingSubmit" if case == "pending" else "PreSubmitted")
    facts = []
    if case in ("partial", "short_history"):
        new["remaining_quantity"] = 153
        if case == "partial":
            facts = [
                dict(
                    exec_id="1",
                    order_ref="root",
                    order_id=7,
                    client_id=11,
                    perm_id=999,
                    contract=new["contract"],
                    side="SLD",
                    quantity=30,
                )
            ]
    if case == "other":
        new["perm_id"] = 998
    if case == "wrong_price":
        new["stop_price"] = 12.12
    rows = {"old": [old], "duplicate": [new, new], "missing": []}.get(case, [new])
    result = confirmed_change(
        dict(open_orders=rows, executions=facts), request, old, 11, 1001
    )
    if case in ("match", "partial"):
        assert result.order_id == "11:7" and result.filled_quantity == (
            30 if case == "partial" else 0
        )
    else:
        assert result is None


def test_unconfirmed_exposure():
    """改量互斥、独立卖单双计、重启和未知回执情况下的数量与暴露时间。"""
    from qrs.brokers.contracts import BrokerOrderStatus
    from qrs.deployment.runtime.vnpy.protection import (
        current_exposure,
        progress,
        remaining_sales,
    )

    work = WorkingInstructions({})
    root = stop("root", 100)
    request = root.to_broker_request(AT)
    tickets = {
        "11:7": BrokerOrderStatus(order_id="11:7", request=request, state="open")
    }
    pending = request.model_copy(
        update=dict(
            client_order_id="next", replaces_order_id="11:7", quantity=Decimal(183)
        )
    )
    sale = request.model_copy(
        update=dict(client_order_id="other", quantity=Decimal(10))
    )
    assert remaining_sales("DEMO", tickets, [pending, sale]) == "193"
    assert remaining_sales("DEMO", {}, [pending]) is None
    rows = [dict(symbol="DEMO", owned="183", covered="100", confirmed=False)]
    start = progress(None, rows, tickets, work, AT, [pending])
    assert start["active"]["DEMO"]["missing"] == "83"
    assert start["active"]["DEMO"]["possible_sales"] == "183"
    rows = [dict(symbol="DEMO", owned="83", covered="0", confirmed=False)]
    mid = progress(start, rows, {}, work, AT + timedelta(seconds=4))
    now = AT + timedelta(seconds=468)
    assert (
        Decimal(current_exposure(mid["active"]["DEMO"], now)["share_seconds"]) == 38844
    )
    end = progress(mid, [], {}, work, now)
    assert not end["active"] and end["closed"]["DEMO"]["reason"] == "flat"
    assert Decimal(end["closed"]["DEMO"]["share_seconds"]) == 38844
    assert progress(end, [], {}, work, now) is None
    with pytest.raises(ValueError, match="倒退"):
        progress(mid, [], {}, work, AT)


@pytest.mark.parametrize("phase", ["unknown", "recorded"])
def test_retire_only_proven_unwritten(phase):
    """未知和已收到但未投递的回执都不能模拟取消，也不能释放卖出预留。"""
    from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio

    work = WorkingInstructions({})
    sell = OrderIntent(
        client_order_id="exit",
        quantity=1,
        symbol="DEMO",
        side="sell",
        order_type="market",
        reduce_only=True,
        effective_at=AT,
        expires_at=AT + timedelta(seconds=10),
    )
    work.add([sell])
    runtime = SimpleNamespace(
        engine=SimpleNamespace(working=work),
        store=SimpleNamespace(event=lambda key: True),
        session=SimpleNamespace(submission_phase=lambda key: phase),
    )
    with pytest.raises(PermissionError, match="禁止按未发送退休"):
        NativePortfolio._retire_pending(runtime)
    assert not work.done and not work.retired


@pytest.mark.parametrize(
    "case",
    [
        "quote",
        "snapshot",
        "stale",
        "price",
        "identity",
        "unknown",
        "retired",
        "different",
        "shorter",
        "expired",
        "gap",
        "competing",
        "disabled",
        "exhausted",
        "closed",
        "foreign",
        "late",
    ],
)
def test_recheck_original_request(case):
    """原票仍有效。只允许未写出、未过期、无竞争卖单的改量请求等报价。"""
    from qrs.brokers.contracts import (
        AccountSnapshotChanged,
        BrokerOrderStatus,
        QuoteUnavailable,
    )
    from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio
    from qrs.deployment.runtime.vnpy.protection import defer_unwritten, progress

    work = WorkingInstructions({})
    first = stop("first", 100)
    second = stop("second", 183, target="first")
    work.add([first, second])
    work.done["first"] = "11:7"
    work.current["11:7"] = "first"
    tickets = {
        "11:7": BrokerOrderStatus(
            order_id="11:7", request=first.to_broker_request(AT), state="open"
        )
    }
    req = second.to_broker_request(AT).model_copy(
        update=dict(replaces_order_id="11:7", original_client_id="first")
    )
    coverage = [dict(symbol="DEMO", owned="183", covered="100", confirmed=False)]
    state = progress(None, coverage, tickets, work, AT)
    gap = state["active"]["DEMO"]
    if case == "competing":
        gap["possible_sales"] = "120"
    if case == "gap":
        gap["missing"] = "0"
    if case == "exhausted":
        gap["attempts"] = 50
    now = AT + timedelta(seconds=dict(expired=30, late=28).get(case, 1))
    policy = SimpleNamespace(
        protection_recheck_seconds=dict(disabled=None, late=27).get(case, 45),
        protection_expires_at=AT + timedelta(seconds=60),
    )
    session = SimpleNamespace(
        manifest=SimpleNamespace(execution_policy=policy),
        clock=SimpleNamespace(now=lambda: now),
        session_grant=dict(
            terms=dict(
                opened=AT.isoformat(),
                closed=(
                    AT if case == "closed" else AT + timedelta(hours=1)
                ).isoformat(),
            )
        ),
        submission_phase=lambda _: dict(
            unknown="unknown", retired="retired_before_send"
        ).get(case, "not_submitted"),
        _protecting_request=None if case == "shorter" else req,
    )
    if case == "different":
        gap["pending"] = ["other"]
    error = {
        "snapshot": AccountSnapshotChanged("changed"),
        "stale": ValueError("stale_quote"),
        "price": ValueError("future_quote"),
        "identity": ValueError("quote_symbol_mismatch"),
        "foreign": QuoteUnavailable("ELSE", "missing"),
    }.get(case, QuoteUnavailable("DEMO", "missing"))
    original = dict(gap)
    actions = []
    runtime = NativePortfolio.__new__(NativePortfolio)
    runtime.protection_state = state
    runtime.session = session
    runtime.gateway = SimpleNamespace(
        record_failure=lambda *_: actions.append("refused")
    )
    runtime.checkpoint = lambda: actions.append("saved")
    session.limits = SimpleNamespace(max_quote_age_seconds=10)
    session.broker = SimpleNamespace(
        prioritize_protection_quote=lambda *args: actions.append(args),
        protection_quote_ready=lambda symbol, since, at, age: (
            symbol == "DEMO" and since < at and age == 10
        ),
    )
    result = runtime._submission_error(req, error)
    if case not in {"quote", "snapshot", "stale"}:
        assert not result and gap == original and actions == ["refused"]
        return
    assert actions == (["saved"] if case == "snapshot" else ["saved", ("DEMO", 10)])
    assert result and gap["since"] == AT.isoformat() and gap["attempts"] == 1
    assert gap["retry_at"] == (now + timedelta(milliseconds=250)).isoformat()
    again = progress(state, coverage, tickets, work, now)
    assert again["active"]["DEMO"]["retry_at"] == gap["retry_at"]
    assert again["active"]["DEMO"]["attempts"] == 1
    runtime.protection_state = again
    expected = now + timedelta(milliseconds=250)
    assert runtime.next_protection_check() == expected
    now += timedelta(milliseconds=50)
    if case == "snapshot":
        assert runtime.next_protection_check() == expected
    else:
        assert runtime.next_protection_check() <= now
    assert work.done == {"first": "11:7"} and not work.retired
    now += timedelta(milliseconds=200)
    assert defer_unwritten(session, req, error, again)
    assert again["active"]["DEMO"]["attempts"] == 2
    final = progress(
        again, [dict(coverage[0], confirmed=True, covered="183")], tickets, work, now
    )
    assert not final["active"] and final["closed"]["DEMO"]["attempts"] == 2


def test_retired_replace_has_no_new_ticket():
    """写出前已拦截的止损改量沿用首次原因，不能伪报同票修改产生第二张票。"""
    from qrs.brokers.contracts import BrokerOrderStatus

    work = WorkingInstructions({})
    first = stop("first", 100)
    work.add([first, stop("second", 183, target="first")])
    work.done["first"] = "11:7"
    work.current["11:7"] = "first"
    root = BrokerOrderStatus(
        order_id="11:7", request=first.to_broker_request(AT), state="open"
    )
    tickets = {"11:7": root}

    def retired(request, **kwargs):
        """重复查询返回已拦截的原登记，没有写出。"""
        return BrokerOrderStatus(
            order_id="retired:second",
            request=request,
            state="canceled",
            broker_status="not_submitted",
            reason="止损已穿越",
        )

    session = SimpleNamespace(
        clock=SimpleNamespace(now=lambda: AT), submit_order=retired
    )
    with pytest.raises(PermissionError, match="止损已穿越"):
        next(work.advance(session, tickets, {"DEMO"}))
    assert tickets == {"11:7": root} and work.current == {"11:7": "first"}
    assert "second" in work.retired and "second" not in work.done


@pytest.mark.parametrize(
    "reported,executed,allowed",
    [
        (0, 100, False),
        (37, 0, False),
        (0, 37, False),
        (37, 37, True),
        (0, 0, True),
        (100, 100, False),
    ],
)
def test_protective_order_waits_for_actual_remaining(reported, executed, allowed):
    """同批加仓 83 股和止损成交。原票剩余量由逐笔与当前状态共同核实。"""
    from qrs.brokers.contracts import BrokerOrderStatus

    work = WorkingInstructions({})
    first = stop("first", 100)
    first_request = first.to_broker_request(AT)
    work.add([first, stop("change", 183, target="first")])
    work.current["11:7"] = "first"
    work.done["first"] = "11:7"
    log = []

    def reply(request, **kw):
        """同票只变总量，旧成交不可清零。"""
        return BrokerOrderStatus(
            order_id="11:7",
            request=request,
            filled_quantity=reported,
            state="filled"
            if reported == 100
            else "partially_filled"
            if reported
            else "open",
        )

    def submit(request, **kw):
        """真正调用次数由独立列表记录。"""
        log.append(request)
        return reply(request)

    session = SimpleNamespace(
        clock=SimpleNamespace(now=lambda: AT),
        submission_phase=lambda key: "not_submitted",
        submit_order=submit,
        order_status=lambda ticket, request: reply(request),
    )
    tickets = {"11:7": reply(first_request)}
    results = list(
        work.advance(session, tickets, {"DEMO"}, consumed={"11:7": Decimal(executed)})
    )
    assert len(log) == len(results) == int(allowed)
    if allowed:
        assert log[0].quantity == 183 and log[0].original_client_id == "first"
        assert (
            results[0].request.quantity - results[0].filled_quantity == 183 - executed
        )
    elif reported == 100:
        assert work.retired == {"change"}
    else:
        assert not work.retired and work.current == {"11:7": "first"}
