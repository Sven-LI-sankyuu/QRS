"""两只股票跨过半日市和长周末，核对两个原生驱动与独立模拟账本。"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import create_model
from support.replay_fixtures import quote

from qrs.brokers.orders.intent import OrderIntent
from qrs.deployment.controls.session_inputs import authorize_session
from qrs.deployment.releases import input_revisions
from qrs.deployment.runtime import events_loop
from qrs.io import publish_json

FIRST = datetime(2026, 12, 24, 14, 30, tzinfo=UTC)
LAST = datetime(2026, 12, 28, 14, 30, tzinfo=UTC)
CLOSE = FIRST + timedelta(minutes=210)


class Pair:
    """每只限价买两股，成交即按原数量保护，卖出后按实际成交减少持仓。"""

    def __init__(self):
        """保存逐笔增量与时段内首次决策的仓位。"""
        self.fills = []
        self.positions = {}
        self.decisions = []

    def dump_state(self):
        """输出可独立验算的状态。"""
        return vars(self).copy()

    def load_state(self, state):
        """从原生检查点恢复。"""
        if state:
            vars(self).update(state)

    def quote_symbols(self, features):
        """观察同一组原始报价。"""
        return ("A", "B")

    def on_bar(self, context):
        """第二日只记录状态，不增仓。"""
        self.decisions.append([context.input_version, self.positions.copy()])
        if len(self.decisions) > 1:
            return []
        return [
            OrderIntent(
                client_order_id="entry-" + symbol,
                symbol=symbol,
                quantity=2,
                side="buy",
                order_type="limit",
                limit_price=100,
                effective_at=context.decision_at + timedelta(seconds=1),
                expires_at=context.decision_at + timedelta(seconds=10),
            )
            for symbol in self.quote_symbols(context.features)
        ]

    def on_fill(self, entry, *, at):
        """逐笔核算经济结果。"""
        symbol = entry.symbol
        quantity = int(entry.quantity)
        self.fills.append(
            [symbol, quantity, float(entry.price), float(entry.commission)]
        )
        self.positions[symbol] = self.positions.get(symbol, 0) + quantity
        if quantity < 0:
            return []
        return [
            OrderIntent(
                client_order_id="protect-" + symbol,
                symbol=symbol,
                quantity=quantity,
                side="sell",
                order_type="stop",
                stop_price=95,
                time_in_force="gtc",
                reduce_only=True,
                effective_at=at + timedelta(microseconds=1),
                expires_at=at + timedelta(seconds=10),
            )
        ]


@pytest.fixture
def template(monkeypatch, tmp_path):
    """使用本机原生引擎与隔离状态目录。"""
    pytest.importorskip("vnpy_sqlite")
    from vnpy.trader import engine as trader

    from qrs.deployment.runtime.vnpy import portfolio
    from qrs.strategy.adapters.vnpy.signals import SignalPortfolio

    class Template(SignalPortfolio):
        """两端同一组合策略。"""

        rule_factory = staticmethod(Pair)
        required_order_types = ("limit", "stop")

    (tmp_path / ".vntrader").mkdir()
    monkeypatch.chdir(tmp_path)
    for mod in (trader, portfolio):
        monkeypatch.setattr(mod, "TRADER_DIR", tmp_path)
    return Template


def quotes(at, volume, price):
    """明确逐次可成交量，周一先跳空后反弹，反弹时没有新流动性。"""
    return [
        quote(k, at=at, volume=volume, price=price if k == "A" else 100) for k in "AB"
    ]


def timeline():
    """每个驱动从相同原始市场事件独立构造行情。"""
    return [
        (FIRST, 0, 100, True),
        (FIRST + timedelta(seconds=1), 2, 100, False),
        (FIRST + timedelta(seconds=2), 0, 100, False),
        (LAST, 1, 94, False),
        (LAST + timedelta(seconds=1), 0, 101, True),
        (LAST + timedelta(seconds=2), 1, 101, False),
    ]


def expected(versions):
    """用手算结果约束两端，最后一股在反弹后按市价卖出。"""
    return dict(
        positions={"A": 0, "B": 2},
        fills=[
            ["A", 2, 100, 0.2],
            ["B", 2, 100, 0.2],
            ["A", -1, 94, 0.094],
            ["A", -1, 101, 0.101],
        ],
        decisions=[[versions[0], {}], [versions[1], {"A": 1, "B": 2}]],
    )


@pytest.mark.parametrize("exit_market", [False, True])
def test_history_partial_stop(template, exit_market):
    """触发保护和撤保护后的普通市价退出均按实际买一深度核销。"""
    from vnpy.trader.constant import Exchange, Interval
    from vnpy.trader.object import BarData

    from qrs.experiment.backtest.engines.vnpy.signals import SignalBacktestingEngine

    engine = SignalBacktestingEngine(exchange="SMART", currency="USD")
    keys = ["A.SMART", "B.SMART"]
    engine.set_parameters(
        vt_symbols=keys,
        interval=Interval.MINUTE,
        start=FIRST,
        end=LAST + timedelta(minutes=2),
        rates=dict.fromkeys(keys, 0.001),
        slippages=dict.fromkeys(keys, 0),
        sizes=dict.fromkeys(keys, 1),
        priceticks=dict.fromkeys(keys, 0.01),
        capital=1000,
    )
    rows = timeline()
    if exit_market:

        class PlannedExit(Pair):
            """另一种退出规则先确认保护撤销，再按实际剩余深度卖出。"""

            def on_bar(self, context):
                """第一个时段沿用入场，第二个时段请求退出。"""
                actions = super().on_bar(context)
                if actions:
                    return actions
                fields = dict(
                    symbol="A",
                    side="sell",
                    quantity=2,
                    reduce_only=True,
                    effective_at=context.decision_at + timedelta(seconds=1),
                    expires_at=context.decision_at + timedelta(seconds=10),
                )
                return [
                    OrderIntent(
                        **fields,
                        client_order_id="release-A",
                        action="cancel",
                        target_client_order_id="protect-A",
                        order_type="stop",
                        stop_price=95,
                        time_in_force="gtc",
                    ),
                    OrderIntent(
                        **fields,
                        client_order_id="exit-A",
                        order_type="market",
                        after_client_order_ids=("release-A",),
                    ),
                ]

        template.rule_factory = staticmethod(PlannedExit)
        template.required_order_types = ("market", "limit", "stop")
        rows = (
            rows[:3]
            + [(LAST, 0, 100, True)]
            + [
                (at + timedelta(seconds=1), volume, price, False)
                for at, volume, price, _ in rows[3:]
            ]
        )
    engine.add_strategy(template, {})
    engine.strategy.inited = engine.strategy.trading = True
    versions = ["first", "next"]
    for at, size, price, decide in rows:
        book = {q.symbol: q for q in quotes(at, size, price)}
        bars = {
            k + ".SMART": BarData(
                symbol=k,
                exchange=Exchange.SMART,
                datetime=at,
                gateway_name="HISTORY",
                open_price=100,
                high_price=105,
                low_price=90,
                close_price=float(q.bid),
                volume=size,
            )
            for k, q in book.items()
        }
        decision = dict(
            available_at=at, input_version=versions[int(at >= LAST)], features={}
        )
        account = engine.consume(at, bars, decision if decide else None, book)
        if price == 94:
            assert float(account.cash) == pytest.approx(693.506)
            assert sorted(r.filled_quantity for r in account.open_orders) == [0, 1]
    result = expected(versions)
    if exit_market:
        result["decisions"][1][1]["A"] = 2
    assert engine.strategy.rule.dump_state() == result
    assert float(account.cash) == pytest.approx(794.405)
    assert [o.request.symbol for o in account.open_orders] == ["B"]


@pytest.fixture
def carry(runtime_factory, template, monkeypatch, tmp_path, request):
    """使用本地模拟账本和真实发布事件循环，记录券商实际收到的每条命令。"""
    from support.replay_fixtures import ManagedCore

    managed = getattr(request, "param", None) == "managed"
    if getattr(request, "param", None) == "memory":
        import sqlite3
        from types import SimpleNamespace

        from qrs.brokers.adapters.simulated import broker as simulated

        # 独立订单簿只驻留内存，部署检查点照常落盘。新会话重新查询同一本账。
        uri = f"file:{tmp_path.name}?mode=memory&cache=shared"
        anchor = sqlite3.connect(uri, uri=True)
        request.addfinalizer(anchor.close)

        def connect(database, *, timeout):
            """只替换模拟券商的存储介质。"""
            assert database.name == "paper.db"
            return sqlite3.connect(uri, timeout=timeout, uri=True)

        monkeypatch.setattr(simulated, "sqlite3", SimpleNamespace(connect=connect))
    if managed:
        template.rule_factory = staticmethod(ManagedCore)
        template.required_order_types = ("limit", "market", "stop")
        template.requires_order_modification = True
    fixture = runtime_factory(template.rule_factory(), commission_bps="10")
    session, clock = fixture.session, fixture.clock
    session.disconnect()
    manifest = session.manifest
    session.manifest = manifest = type(manifest).model_validate(
        {
            **manifest.model_dump(),
            "symbols": ["A", "B"],
            "execution_policy": dict(
                allow_order_submission=True,
                session_scoped=True,
                authorization_expires_at=LAST + timedelta(days=1),
            ),
        }
    )
    root = session.registry.directory(manifest.deployment_id)
    publish_json(
        root / "releases" / (manifest.release_id + ".json"),
        dict(
            deployment_id=manifest.deployment_id,
            release_id=manifest.release_id,
            sha256="a" * 64,
        ),
    )
    monkeypatch.setattr(
        events_loop,
        "get_strategy",
        lambda key: (None, template, create_model("Parameters")),
    )
    monkeypatch.setattr(events_loop, "BrokerDeploymentSession", lambda *args: session)
    broker = session.broker
    submit, cancel = broker.submit_order, broker.cancel_order
    writes = []

    def submit_order(request):
        """以实际跨过账户控制的请求为准。"""
        writes.append(request.client_order_id)
        return submit(request)

    def cancel_order(ticket):
        """核对是否误撤隔夜保护。"""
        writes.append("cancel:" + ticket)
        return cancel(ticket)

    monkeypatch.setattr(broker, "submit_order", submit_order)
    monkeypatch.setattr(broker, "cancel_order", cancel_order)

    class PublishClock(datetime):
        """使用受控的盘前归档时刻。"""

        @classmethod
        def now(cls, tz=None):
            """与本地券商共享注入时钟。"""
            return clock.now()

    monkeypatch.setattr(input_revisions, "datetime", PublishClock)

    def grant(at, symbols):
        """日包按开盘截止提交，时段授权另行签发。"""
        day = at.date().isoformat()
        clock.advance(at - timedelta(minutes=10))
        source = tmp_path / (day + ".txt")
        source.write_text(json.dumps(symbols))
        revision = input_revisions.publish_input_revision(
            root / "session-inputs",
            strategy_id=manifest.strategy_id,
            source_revision=day,
            symbols=symbols,
            available_at=clock.now(),
            inputs={"members": source},
            publish_before=at,
        )
        authorize_session(
            session.registry,
            manifest,
            day,
            revision.digest,
            now=clock.now(),
            operator="fixture",
        )
        return revision.digest

    def run(rows, version):
        """逐条推进模拟时钟，传入独立生成的原始双边报价。"""

        def stream():
            """每次仅揭示当时可知的输入。"""
            for at, size, price, decide in rows:
                clock.advance(at)
                yield events_loop.DeploymentEvent(
                    event_id=at.isoformat(),
                    quotes=quotes(at, size, price),
                    decision=dict(
                        available_at=at,
                        signal_at=at,
                        input_version=version,
                        features=dict(kind=decide) if managed else {},
                    )
                    if decide
                    else None,
                ).model_dump_json()
            if clock.now() < CLOSE:
                clock.advance(CLOSE)

        events_loop.run_events(session.settings, manifest, stream(), confirm=True)

    version = grant(FIRST, ["A", "B"])
    clock.advance(FIRST)
    if managed:
        run(
            [
                (FIRST, 0, 100, "buy"),
                (FIRST + timedelta(seconds=1), 2, 100, False),
                (FIRST + timedelta(seconds=2), 2, 100, False),
                (FIRST + timedelta(seconds=3), 0, 100, False),
            ],
            version,
        )
    else:
        run(timeline()[:3], version)
    assert session.kill_switch.sequence() == 0
    assert fixture.store.latest_payload("vnpy_shutdown") == {"state": "verified"}
    assert session.registry.control(manifest.deployment_id)["state"] == "active"
    assert writes == (
        ["buy", "stop-1", "stop-2"]
        if managed
        else ["entry-A", "entry-B", "protect-A", "protect-B"]
    )
    return fixture, writes, grant, run, version


@pytest.mark.parametrize("carry", ["disk", "memory"], indirect=True)
def test_early_close_carry(carry, tmp_path):
    """隔夜部分成交先于进程重建，原票先恢复归属，下一页重复行情无新经济效果。"""
    fixture, writes, grant, run, first = carry
    broker, clock = fixture.session.broker, fixture.clock
    tickets = {o.request.symbol: o.order_id for o in broker.open_orders()}
    assert set(tickets) == {"A", "B"}
    assert broker.account_snapshot().cash == Decimal("599.6")
    (tmp_path / "independent-web-build").write_text("unrelated")
    second = grant(LAST, ["B"])
    clock.advance(LAST)
    broker.process_quote(quote("A", at=LAST, price=94, volume=1))
    assert broker.account_snapshot().cash == Decimal("693.506")
    run(timeline()[3:5], second)
    assert {o.request.symbol: o.order_id for o in broker.open_orders()} == tickets
    assert {
        p["symbol"]: int(p["covered"])
        for p in fixture.store.latest_payload("session_reconciled")["protection"]
    } == {"A": 1, "B": 2}
    run(timeline()[4:], second)
    assert broker.account_snapshot().cash == Decimal("794.405")
    assert [o.order_id for o in broker.open_orders()] == [tickets["B"]]
    state = fixture.store.latest_payload("vnpy_checkpoint")
    assert len(state["fills"]) == 4
    assert state["variables"]["rule_state"] == expected([first, second])
    assert writes == ["entry-A", "entry-B", "protect-A", "protect-B"]
    assert fixture.session.kill_switch.sequence() == 0


@pytest.mark.parametrize("fault", ["halt", "cancelled", "missing", "stale", "holiday"])
def test_overnight_veto(carry, fault):
    """人工停单、原保护消失、缺日包、假期和旧时段输入均不能激活普通交易。"""
    fixture, writes, grant, run, first = carry
    session, clock = fixture.session, fixture.clock
    if fault == "holiday":
        with pytest.raises(ValueError):
            grant(FIRST + timedelta(days=1), ["A"])
        return
    version = first if fault == "missing" else grant(LAST, ["B"])
    clock.advance(LAST)
    if fault == "halt":
        session.kill_switch.halt("人工停止", operator="operator", explicit=True)
    if fault == "cancelled":
        session.broker.cancel_order(session.broker.open_orders()[0].order_id)
    with pytest.raises((PermissionError, ValueError, FileNotFoundError)):
        run(timeline()[4:], first if fault == "stale" else version)
    assert len(writes) == (5 if fault == "cancelled" else 4)
    if fault == "halt":
        assert session.kill_switch.status().reason == "人工停止"


def test_signed_revision_is_not_latest(carry, tmp_path):
    """授权后同日出现另一份研究日包，展示和执行都必须选择显式绑定的版本。"""
    from qrs.deployment.controls.session_inputs import current_session
    from qrs.deployment.query.readiness import readiness
    from qrs.io import sha256_file, write_json, write_yaml

    fixture, _, grant, _, _ = carry
    session, clock = fixture.session, fixture.clock
    config = session.manifest
    folder = session.registry.directory(config.deployment_id)
    package = folder / "release_bundles" / config.release_id
    write_yaml(package / "deployment.yaml", config.model_dump(mode="json"))
    identity = dict(release_id=config.release_id, deployment_id=config.deployment_id)
    write_json(
        package / "release.json",
        dict(
            **identity,
            files={"deployment.yaml": sha256_file(package / "deployment.yaml")},
        ),
    )
    write_json(
        folder / "releases" / (config.release_id + ".json"),
        dict(**identity, sha256=sha256_file(package / "release.json")),
    )
    version = grant(LAST, ["B"])
    later = tmp_path / "other.json"
    write_json(later, ["A"])
    input_revisions.publish_input_revision(
        folder / "session-inputs",
        strategy_id=config.strategy_id,
        source_revision="extra",
        symbols=["A"],
        available_at=clock.now(),
        inputs={"members": later},
        publish_before=LAST,
    )
    write_json(
        session.settings.config_root / "deployments" / (config.deployment_id + ".yaml"),
        dict(calendar="XNYS", entry_minutes=60, input_directory="session-inputs"),
    )
    clock.advance(LAST)
    status = dict(
        health=dict(status="ok"),
        lifecycle="active",
        execution_gate=dict(state="disarmed"),
    )
    observed = readiness(
        session.settings,
        session.registry.get(config.deployment_id),
        status,
        clock.now(),
    )
    checks = {c["name"]: c for c in observed["checks"]}
    assert checks["authorization"]["state"] == "verified"
    assert checks["execution"]["state"] == "blocked"
    assert (
        checks["input"]["version"]
        == current_session(session)["terms"]["revision"]["digest"]
        == version
    )


@pytest.mark.parametrize("send", [False, True])
def test_local_scoped_hook(send):
    """本地合成日包允许冻结轮询入口，权限保留在原合同。"""
    from qrs.deployment.definition.manifest import DeploymentManifest

    config = dict(
        deployment_id="sample",
        strategy_id="pair",
        release_id="one",
        deployment_hook="prices",
        account_digest="a" * 20,
        broker={"kind": "paper_sim"},
        observation_only=False,
        execution_policy=dict(
            allow_order_submission=send,
            session_scoped=True,
            authorization_expires_at=LAST,
        ),
        risk_limits=dict(max_order_notional=1000),
    )
    result = DeploymentManifest.model_validate(config)
    assert result.execution_policy.allow_order_submission is send
    with pytest.raises(ValueError):
        DeploymentManifest.model_validate(dict(config, broker={"kind": "ibkr"}))


def test_native_original_reference():
    """以匿名原票构单，再把同一成交放入两次完整快照及一次增量。"""
    from collections import defaultdict
    from queue import SimpleQueue
    from types import SimpleNamespace
    from unittest.mock import Mock

    from vnpy.event import EventEngine
    from vnpy.trader.constant import Exchange

    from qrs.brokers.adapters.ibkr.native_facts import NativeIbkrFacts
    from qrs.brokers.adapters.ibkr.vnpy_order_execution import VnpyIbkrOrderExecutor
    from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus
    from qrs.deployment.runtime.vnpy.gateway import AccountGateway

    executor = VnpyIbkrOrderExecutor(
        SimpleNamespace(clientid=42, account="SYNTHETIC", orderid=0),
        {8: SimpleNamespace(conId=8, symbol="A")},
    )
    executor.price_rules[8] = [(0, 0.01)]
    initial = BrokerOrderRequest(
        client_order_id="first",
        symbol="A",
        side="sell",
        quantity=7,
        order_type="stop",
        stop_price=98,
        reduce_only=True,
        time_in_force="gtc",
    )
    original = executor.prepare(initial, 8)
    req = initial.model_copy(
        update=dict(
            quantity=Decimal(18),
            client_order_id="change",
            replaces_order_id="42:1",
            original_client_id="first",
        )
    )
    updated = executor.prepare(req, 8, original=original.identity)
    assert updated.order.orderId == original.order.orderId
    assert updated.order.orderRef == original.order.orderRef == "first"
    raw = dict(
        exec_id="SYN-1",
        broker_time="20261224-14:31:02",
        contract=dict(conId=8, secType="STK", currency="USD", symbol="A"),
        order_ref=updated.order.orderRef,
        quantity=1,
        price=97,
        side="SLD",
        client_id=42,
        order_id=1,
    )
    facts = NativeIbkrFacts(
        SimpleNamespace(output=SimpleQueue()),
        SimpleNamespace(
            execution_timezone="UTC",
            config=SimpleNamespace(client_id=42),
            source_symbol=lambda contract: contract["symbol"],
        ),
    )
    now = FIRST + timedelta(seconds=63)
    facts.now = lambda: now
    rows = facts.statements(
        FIRST,
        now,
        complete_snapshot={"executions": [raw], "completed_at": now.isoformat()},
    )
    gateway = AccountGateway(EventEngine(), "QRS")
    gateway.session = SimpleNamespace(
        clock=SimpleNamespace(now=facts.now),
        manifest=SimpleNamespace(broker=SimpleNamespace(kind="ibkr")),
    )
    gateway.exchange = Exchange.SMART
    gateway.filled = defaultdict(Decimal)
    gateway.on_trade = Mock(side_effect=lambda trade: trade.extra.update(consumed=True))
    receipt = BrokerOrderStatus(
        order_id="42:1", request=req, state="partially_filled", filled_quantity=1
    )
    gateway.restore({"42:1": receipt.model_dump(mode="json")})
    seen = set()
    for complete in (False, True, True):
        gateway.deliver([*rows, *rows], seen, now, complete=complete)
        assert gateway.filled["42:1"] == 1
    gateway.on_trade.assert_called_once()
    trade = gateway.on_trade.call_args.args[0]
    assert (
        trade.extra["source_fact"].client_order_id
        == trade.extra["fact"].client_order_id
        == "first"
    )
    assert (
        trade.extra["fact"].quantity == -1
        and req.quantity - gateway.filled["42:1"] == 17
    )


@pytest.mark.parametrize("when", ["prior", "during", "rejected"])
def test_retire_exit_after_stop_race(when):
    """先决保护在撤销前后部分成交或改量失败，后继退出不能越过净仓。"""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from qrs.brokers.contracts import BrokerOrderStatus
    from qrs.brokers.orders.working import WorkingInstructions
    from qrs.data.instruments.clock import SimulationClock

    terms = dict(
        symbol="A",
        side="sell",
        reduce_only=True,
        effective_at=FIRST,
        expires_at=FIRST + timedelta(seconds=15),
    )
    prior = OrderIntent(
        **terms,
        client_order_id="initial",
        order_type="stop",
        quantity=18,
        stop_price=98,
        time_in_force="gtc",
    )
    request = prior.to_broker_request(FIRST)
    adjust = prior.model_copy(
        update=dict(
            client_order_id="change",
            target_client_order_id="initial",
            action="replace" if when == "rejected" else "cancel",
        )
    )
    exit_order = OrderIntent(
        **terms,
        client_order_id="sale",
        order_type="market",
        quantity=18,
        after_client_order_ids=("change",),
    )
    work = WorkingInstructions({})
    work.add([prior, adjust, exit_order])
    work.done["initial"] = "ticket"
    work.current["ticket"] = "initial"
    receipt = BrokerOrderStatus(
        order_id="ticket",
        request=request,
        state="partially_filled" if when == "prior" else "open",
        filled_quantity=int(when == "prior"),
    )
    tickets = {"ticket": receipt}
    session = SimpleNamespace(
        clock=SimulationClock(FIRST),
        cancel_order=Mock(),
        submit_order=Mock(
            return_value=receipt.model_copy(update={"state": "rejected"})
        ),
        order_status=Mock(
            return_value=receipt.model_copy(
                update=dict(state="canceled", filled_quantity=Decimal(1))
            )
        ),
    )
    with pytest.raises(ValueError, match="保护|先决"):
        list(work.advance(session, tickets, {"A"}))
    if when == "rejected":
        assert tickets["ticket"] == receipt and work.current["ticket"] == "initial"
        assert session.submit_order.call_count == 1
    else:
        session.submit_order.assert_not_called()


@pytest.mark.parametrize("carry", ["managed"], indirect=True)
@pytest.mark.parametrize("stop_first", [True, False])
def test_single_position_reuses_session(carry, stop_first):
    """沿用另一项既有规则，隔夜触发原保护后只撤余单，按实仓退出三股。"""
    fixture, writes, grant, run, _ = carry
    broker = fixture.session.broker
    (stop,) = broker.open_orders()
    assert stop.request.quantity == 4 and broker.account_snapshot().cash == Decimal(
        "599.6"
    )
    second = grant(LAST, ["A"])
    fixture.clock.advance(LAST)
    broker.process_quote(quote("A", at=LAST, price=94, volume=1))
    run([(LAST + timedelta(seconds=1), 0, 101, False)], second)
    (left,) = broker.open_orders()
    assert left.order_id == stop.order_id and left.filled_quantity == 1
    assert broker.account_snapshot().cash == Decimal("693.506")
    rows = [
        (LAST + timedelta(seconds=2), 0, 101, "exit"),
        (LAST + timedelta(seconds=3), 3 if stop_first else 0, 101, False),
        (LAST + timedelta(seconds=4), 3, 101, False),
    ]
    if stop_first:
        with pytest.raises(ValueError, match="撤保护前已有成交"):
            run(rows, second)
        assert fixture.session.kill_switch.status().state == "halted"
        assert writes == ["buy", "stop-1", "stop-2"]
    else:
        run(rows, second)
        assert writes == ["buy", "stop-1", "stop-2", "cancel:" + stop.order_id, "exit"]
    assert not broker.open_orders() and not broker.positions()
    assert broker.account_snapshot().cash == Decimal("996.203")
    last = fixture.store.latest_payload("vnpy_checkpoint")
    assert last["variables"]["rule_state"]["quantity"] == 0
    assert len(last["fills"]) == 4


def test_opening_cutoff_preserves_both_tickets(carry, tmp_path):
    """盘前已知的文件到开盘才提交，不能激活，也不能改变两张原保护。"""
    fixture, writes, _, run, first = carry
    session = fixture.session
    folder = session.registry.directory(session.manifest.deployment_id)
    path = tmp_path / "late.json"
    previous = session.broker.open_orders()
    fixture.clock.advance(LAST)
    path.write_text('["A","B"]')
    with pytest.raises(ValueError, match="截止"):
        input_revisions.publish_input_revision(
            folder / "session-inputs",
            strategy_id=session.manifest.strategy_id,
            source_revision="late",
            symbols=["A", "B"],
            available_at=LAST - timedelta(minutes=1),
            inputs={"members": path},
            publish_before=LAST,
        )
    with pytest.raises(FileNotFoundError):
        run(timeline()[4:], first)
    assert session.broker.open_orders() == previous and len(writes) == 4


@pytest.mark.parametrize("carry", ["managed"], indirect=True)
def test_overnight_unknown_cancel(carry, monkeypatch):
    """带仓退出时撤单响应丢失，仅回读原票，禁止重复撤销和后继卖出。"""
    fixture, writes, grant, run, _ = carry
    session = fixture.session
    broker = session.broker
    (initial,) = broker.open_orders()
    cancel = broker.cancel_order

    def lost(ticket):
        """受理后模拟网络中断。"""
        cancel(ticket)
        raise ConnectionError("lost-cancel")

    monkeypatch.setattr(broker, "cancel_order", lost)
    version = grant(LAST, ["A"])
    fixture.clock.advance(LAST)
    with pytest.raises(
        PermissionError, match="cancellation_outcome_unknown_requires_reconciliation"
    ) as rejected:
        run(
            [(LAST, 0, 101, "exit"), (LAST + timedelta(seconds=1), 0, 101, False)],
            version,
        )
    assert isinstance(rejected.value.__context__, ConnectionError)
    assert session.kill_switch.status().state == "halted"
    session.connect()
    try:
        for _ in range(2):
            assert session.reconcile_cancellation(initial.order_id).state == "canceled"
        assert session.kill_switch.status().state == "halted"
        assert writes == ["buy", "stop-1", "stop-2", "cancel:" + initial.order_id]
        assert (
            sum(p.quantity for p in broker.positions()) == 4
            and not broker.open_orders()
        )
    finally:
        session.disconnect()


def test_identical_feedback_each_callback(template, runtime_factory, tmp_path):
    """固定同一笔原单及两次部分回报，逐次比对原生历史和部署回调，不运行第二次撮合。"""
    from support.replay_fixtures import ManagedCore
    from vnpy.trader.constant import Direction, Exchange, Status
    from vnpy.trader.object import OrderData, TradeData

    from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry
    from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio
    from qrs.experiment.backtest.engines.vnpy.signals import SignalBacktestingEngine
    from qrs.strategy.definition.core import StrategyContext

    template.rule_factory = staticmethod(ManagedCore)
    template.required_order_types = ("limit", "market", "stop")
    template.requires_order_modification = True
    fixture = runtime_factory(ManagedCore(), commission_bps="10")
    session = fixture.session
    session.manifest = session.manifest.model_copy(update={"symbols": ("A",)})
    host = NativePortfolio(template, session, fixture.store)
    history = SignalBacktestingEngine(exchange="SMART", currency="USD")
    history.vt_symbols = ["A.SMART"]
    history.rates = {"A.SMART": 0.001}
    history.sizes = {"A.SMART": 1}
    history.add_strategy(template, {})
    trace = []

    def compare(name, qty, reports):
        """仓位、规则、动作和决策内容逐次相等。决策编号包含各自运行身份。"""

        def snapshot(strategy):
            """只移除与本次策略实例绑定的决策编号。"""
            return dict(
                position=dict(strategy.pos_data),
                rule=strategy.rule_state,
                work=strategy.strategy_engine.working.snapshot(),
                decisions=[
                    {k: v for k, v in r.items() if k != "decision_id"}
                    for r in strategy.decision_records
                ],
            )

        row = snapshot(history.strategy)
        assert row == snapshot(host.strategy), name
        assert row["position"].get("A.SMART", 0) == row["rule"]["quantity"] == qty
        assert row["rule"]["order_reports"] == reports
        trace.append(dict(event=name, **row))

    def decision(at, kind, quantity, cash):
        """固定同一份已知资金、净量和报价。"""
        history.datetime = at
        fixture.clock.advance(at)
        context = StrategyContext(
            decision_at=at,
            available_at=at,
            input_version=kind,
            portfolio=dict(
                cash=cash,
                equity=Decimal(cash) + quantity * 100,
                available_funds=cash,
                quantities={"A": quantity} if quantity else {},
                currency="USD",
            ),
            quotes={"A": quote("A", at=at)},
            features=dict(kind=kind),
        )
        history.strategy.on_market_input(context)
        host.events.call(host.strategy.on_market_input, context)

    try:
        decision(FIRST, "buy", 0, "1000")
        compare("start", 0, 0)
        start = FIRST + timedelta(seconds=1)
        request = history.working.intents["buy"].to_broker_request(start)
        assert request.quantity == 4 and request.limit_price == 100
        for i, (volume, qty) in enumerate([(1, 1), (3, 4)], 1):
            at = FIRST + timedelta(seconds=i)
            history.datetime = at
            fixture.clock.advance(at)
            common = dict(
                symbol="A",
                exchange=Exchange.SMART,
                orderid="42",
                gateway_name="QRS",
                price=100,
                direction=Direction.LONG,
            )
            order = OrderData(
                **common,
                datetime=start,
                volume=4,
                traded=qty,
                status=Status.PARTTRADED if qty == 1 else Status.ALLTRADED,
            )
            history.port.requests[order.vt_orderid] = request
            order.extra = dict(
                at=at,
                fact=BrokerOrderStatus(
                    order_id="QRS.42",
                    request=request,
                    state="partially_filled" if qty == 1 else "filled",
                    filled_quantity=qty,
                    submitted_at=start,
                ),
            )
            assert history.order_fact(order) == (order.extra["fact"], at)
            history.strategy.update_order(order)
            host.events.call(host.strategy.update_order, order)
            compare(f"order-{i}", qty - volume, i)
            trade = TradeData(**common, datetime=at, tradeid=f"t{i}", volume=volume)
            fee = Decimal("0.1") * volume
            trade.extra = dict(
                at=at,
                fact=BrokerStatementEntry(
                    entry_id=f"QRS.t{i}",
                    occurred_at=at,
                    kind="fill",
                    currency="USD",
                    cash_amount=-volume * 100 - fee,
                    symbol="A",
                    quantity=volume,
                    price=100,
                    commission=fee,
                    source="vnpy",
                    client_order_id="buy",
                    order_id="QRS.42",
                ),
            )
            assert history.trade_fact(trade) == (trade.extra["fact"], at)
            history.strategy.update_trade(trade)
            host.events.call(host.strategy.update_trade, trade)
            compare(f"fill-{i}", qty, i)
            stop = history.working.intents[f"stop-{i}"]
            assert stop.quantity == qty and stop.persistent_protection
            if i == 2:
                assert (
                    stop.action == "replace" and stop.target_client_order_id == "stop-1"
                )
        decision(FIRST + timedelta(seconds=3), "trim", 4, "599.6")
        compare("reduce", 4, 2)
        assert history.working.intents["trim-stop"].quantity == 2
        assert history.working.intents["trim"].after_client_order_ids == ("trim-stop",)
        assert not session.broker.open_orders() and not session.broker.positions()
        (tmp_path / "feedback.json").write_text(json.dumps(trace, ensure_ascii=False))
    finally:
        host.release_resources()
        session.disconnect()


@pytest.mark.parametrize(
    "length,fault",
    [(20, None), (3, "pause"), (3, "missing"), (3, "veto"), (3, "prior_handoff")],
)
def test_cycle_loop(runtime_factory, template, tmp_path, monkeypatch, length, fault):
    """一次启动、一个账本，跨年、周末和半日市，始终保留两张原止损。"""
    from types import SimpleNamespace as NS

    import exchange_calendars as calendars

    from qrs import plugins
    from qrs.deployment.controls import session_inputs
    from qrs.deployment.definition import manifest as definition
    from qrs.deployment.releases import releases

    cal = calendars.get_calendar("XNYS")
    days = [
        row.date().isoformat()
        for row in cal.sessions_in_range("2026-12-24", "2027-02-10")[:length]
    ]
    starts = [cal.session_open(d).to_pydatetime() for d in days]
    ends = [cal.session_close(d).to_pydatetime() for d in days]
    assert ends[0] == CLOSE and starts[1] == LAST
    fixture = runtime_factory(template.rule_factory(), commission_bps="10")
    session, clock = fixture.session, fixture.clock
    session.disconnect()
    registry = session.registry
    dep = session.manifest.deployment_id
    root = registry.directory(dep)
    base = session.manifest.model_dump()
    base.update(
        symbols=["A", "B"],
        deployment_hook="test_cycle",
        execution_policy=dict(
            allow_order_submission=True,
            session_scoped=True,
            cycle_sessions=days,
            authorization_expires_at=ends[-1] + timedelta(minutes=2),
            protection_expires_at=ends[-1] + timedelta(hours=2),
        ),
    )
    manifest = session.manifest = type(session.manifest).model_validate(base)
    with pytest.raises(ValueError):
        type(manifest).model_validate(
            dict(
                base,
                execution_policy=dict(
                    base["execution_policy"], cycle_sessions=days[::2]
                ),
            )
        )
    publish_json(
        root / "releases" / (manifest.release_id + ".json"),
        dict(deployment_id=dep, release_id=manifest.release_id, sha256="a" * 64),
    )
    monkeypatch.setattr(
        events_loop,
        "get_strategy",
        lambda key: (None, template, create_model("Parameters")),
    )
    monkeypatch.setattr(events_loop, "BrokerDeploymentSession", lambda *args: session)
    # 这里只替代工件定位和隔离时钟。实际发布校验由冻结入口验收。
    monkeypatch.setattr(releases, "verify_release", lambda release, sha: None)
    monkeypatch.setattr(definition, "load_deployment_manifest", lambda path: manifest)

    class PublishClock(datetime):
        """盘前只签收实际已经可用的输入。"""

        @classmethod
        def now(cls, tz=None):
            """读取统一模拟时钟。"""
            return clock.now()

    monkeypatch.setattr(input_revisions, "datetime", PublishClock)
    clock.advance(FIRST - timedelta(minutes=30))
    session_inputs.approve_cycle(
        registry,
        manifest,
        tmp_path,
        operator="tester",
        handoff="supervised",
        now=clock.now(),
    )
    seen = []

    def publish(index):
        """盘前生成新日包，后续日的证券清单不包含原 A 仓。"""
        at = starts[index]
        clock.advance(at - timedelta(minutes=10))
        symbols = ["A", "B"] if index == 0 else ["B"]
        source = tmp_path / (days[index] + ".json")
        source.write_text(json.dumps(symbols))
        input_revisions.publish_input_revision(
            root / "session-inputs",
            strategy_id=manifest.strategy_id,
            source_revision=days[index],
            symbols=symbols,
            available_at=clock.now(),
            inputs={"members": source},
            publish_before=at,
        )

    class Feed:
        """每场只推进已知的报价，时钟按离散事件跳到实际开收盘。"""

        def __init__(self, rule):
            """不重建账户或策略持仓。"""
            self.tick = 0

        def bind_session(self, terms, folder):
            """只允许预热时签收一次本日数据。"""
            self.idx = days.index(terms["session"])
            assert clock.now() < starts[self.idx] and folder == root
            self.version = terms["revision"]["digest"]
            seen.append(self.version)

        def dump_state(self):
            """产生按日区分的分钟检查点。后续交易日不应加载昨日的行情状态。"""
            return {"session": days[self.idx], "tick": self.tick}

        def poll_inputs(self, now):
            """首场成交后建立保护，后续日只核实持仓。"""
            tick = self.tick
            self.tick += 1
            if fault == "prior_handoff" and self.idx == 0 and tick == 0:
                # 只构造已完成接续后留在原日志的旧回执，账户行为仍走实际入口。
                fixture.store.append(
                    "protected_release_handoff",
                    dict(to_release=manifest.release_id, revision=self.version),
                    "protected:" + manifest.release_id,
                )
            at = (
                starts[self.idx] + timedelta(seconds=tick)
                if tick < 3
                else ends[self.idx]
            )
            clock.advance(at)
            event = dict(
                event_id=at.isoformat(), quotes=quotes(at, 2 if tick == 1 else 0, 100)
            )
            if tick in (0, 3):
                event["decision"] = dict(
                    signal_at=at,
                    available_at=at,
                    input_version=self.version,
                    features={},
                )
            return [event]

    class Stop:
        """把盘后长等待加速，保留同一连接的盘后账户核验。"""

        def is_set(self):
            """结束只依靠批准过的范围或主动停单。"""
            return False

        def wait(self, seconds):
            """进入下一交易日，注入停单或缺失日包。"""
            if clock.now() < ends[len(seen) - 1]:
                return
            if fault == "pause":
                registry.transition(dep, "paused", "test")
            elif fault == "veto":
                session.kill_switch.halt("operator")
            elif fault == "missing":
                clock.advance(starts[len(seen)])
            else:
                publish(len(seen))

    monkeypatch.setattr(
        plugins,
        "plugin_entries",
        lambda namespace: {"test_cycle": NS(load=lambda: Feed)},
    )
    publish(0)
    assert session_inputs.current_session(session) == session_inputs.current_session(
        session
    )

    def run():
        """从现有持续执行入口启动一次，直到最后授权时段。"""
        events_loop.run_events(
            session.settings, manifest, None, confirm=True, stop=Stop()
        )

    if fault and fault != "prior_handoff":
        with pytest.raises(PermissionError):
            run()
        assert len(seen) == 1 and session.kill_switch.status().state == "halted"
    else:
        run()
        assert len(set(seen)) == length
        assert (
            session.kill_switch.sequence() == 0
            and registry.control(dep)["state"] == "active"
        )
        assert (
            len(list(fixture.store.iter_kind_events({"session_authorization"})))
            == length
        )
        assert (
            len(list(fixture.store.iter_kind_events({"session_reconciled"}))) == length
        )
        assert len(list(fixture.store.iter_kind_events({"vnpy_submission"}))) == 4
        assert fixture.store.latest_payload("vnpy_shutdown") == {"state": "verified"}
        assert {p.symbol: p.quantity for p in session.broker.positions()} == {
            "A": 2,
            "B": 2,
        }
        assert {o.request.client_order_id for o in session.broker.open_orders()} == {
            "protect-A",
            "protect-B",
        }
