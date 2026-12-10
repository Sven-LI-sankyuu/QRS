"""同输入状态与区间内发布切换核验，差额使用 Decimal 精确对平。"""

from datetime import timedelta
from decimal import Decimal

import pytest
from _stage3_fixtures import AT, quote
from _stage3_fixtures import runtime_factory as runtime_factory
from test_event_clock_parity import FutureCore

from qrs.deployment.observation.shadow_diff import analyse_shadow_diff


def test_two_stage_residual(runtime_factory):
    """冻结决策输入重算；逐步替换贡献加未解释残差精确等于总差。"""
    rt = runtime_factory(FutureCore())
    for s in rt.symbols:
        rt.session.broker.process_quote(quote(s))
    rt.decide(
        features={"side": "sell"},
        input_version="version1",
        available_at=AT,
        decision_id="one",
    )
    rt.pending = None
    rt.clock.advance(AT + timedelta(seconds=1))
    rt.session.manifest.release_id = "next-release"
    rt.decide(
        features={"side": "buy"},
        input_version="version2",
        available_at=AT,
        decision_id="two",
    )
    seen = []

    def loader(release):
        """核验每条决策使用自己的实际发布。"""
        seen.append(release)
        return FutureCore()

    def replay(stage, evidence, recomputed):
        """独立受控收益账例：数量、时间、费用差异逐步累计。"""
        assert recomputed[0].side == evidence["context"]["features"]["side"]
        return {
            "reference": "10",
            "signal": "10",
            "constraints": "9.125",
            "execution": "8.1",
            "costs": "7.95",
        }[stage]

    report = analyse_shadow_diff(
        rt.store,
        core_loader=loader,
        replay=replay,
        actual_pnl="15.7",
        reference_pnl="20",
    )
    assert report["status"] == "determined"
    assert seen == ["frozen-core", "next-release"]
    assert all(d["signal_equal"] for d in report["decisions"])
    assert report["components"]["signal_drift"] == "0"
    assert sum(map(Decimal, report["components"].values())) == Decimal("-4.3")
    assert Decimal(report["components"]["unexplained_residual"]) == Decimal("-0.2")


def test_missing_evidence(runtime_factory):
    """没有实盘决策输入时不得声称收益差已解释。"""
    rt = runtime_factory(FutureCore())
    result = analyse_shadow_diff(
        rt.store,
        core_loader=lambda _: None,
        replay=lambda *_: None,
        actual_pnl=0,
        reference_pnl=0,
    )
    assert result["status"] == "undeterminable"


def test_recorded_execution_replay(runtime_factory):
    """实际部分成交与费率通过同一行情路径归因，CLI无需预制贡献值。"""
    from replay.multifactor import (
        RegisteredMultiFactorCore,
    )
    from test_event_clock_parity import timing

    from qrs.deployment.observation.shadow_diff import replay_recorded_shadow

    rt = runtime_factory(RegisteredMultiFactorCore(k=1, buffer=0), commission_bps="10")
    for symbol in rt.symbols:
        rt.session.broker.process_quote(quote(symbol))
    rt.decide(
        features={
            "scores": {"A": 1, "B": 0},
            "timing": timing().model_dump(mode="json"),
        },
        input_version="same-input",
        available_at=AT,
        decision_id="first",
    )
    rt.clock.advance(AT + timedelta(seconds=10))
    for symbol in rt.symbols:
        rt.session.broker.process_quote(quote(symbol, at=rt.clock.now(), volume=5))
    assert rt.activate()[0].filled_quantity == 5
    rt.clock.advance(AT + timedelta(seconds=11))
    for symbol in rt.symbols:
        rt.session.broker.process_quote(
            quote(symbol, price=101, at=rt.clock.now(), volume=0)
        )
    rt.activate()
    report = replay_recorded_shadow(rt.store)
    assert report["status"] == "determined"
    assert Decimal(report["components"]["fee_and_financing_drift"]) == Decimal("-0.5")
    assert sum(map(Decimal, report["components"].values())) == Decimal(
        report["total_difference"]
    )
    assert Decimal(report["components"]["unexplained_residual"]) == 0


def test_shadow_cli_reads_real_replay(runtime_factory, monkeypatch):
    """CLI按正式部署和Run日志找到真实证据，缺少末值时明确不可判定。"""
    import json

    from replay.multifactor import (
        RegisteredMultiFactorCore,
    )
    from test_event_clock_parity import timing
    from typer.testing import CliRunner

    from qrs.cli.app import app

    rt = runtime_factory(RegisteredMultiFactorCore(k=1, buffer=0), name="shadow-cli")
    for symbol in rt.symbols:
        rt.session.broker.process_quote(quote(symbol))
    rt.decide(
        features={
            "scores": {"A": 1, "B": 0},
            "timing": timing().model_dump(mode="json"),
        },
        input_version="frozen@1",
        available_at=AT,
        decision_id="first",
    )
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(rt.session.settings.storage_root))
    before = CliRunner().invoke(
        app, ["deployment", "shadow-diff", "shadow-cli", "--json"]
    )
    assert before.exit_code == 0, before.output
    assert json.loads(before.output)["status"] == "undeterminable"
    rt.clock.advance(AT + timedelta(seconds=10))
    for symbol in rt.symbols:
        rt.session.broker.process_quote(quote(symbol, at=rt.clock.now()))
    rt.activate()
    after = CliRunner().invoke(
        app, ["deployment", "shadow-diff", "shadow-cli", "--json"]
    )
    assert after.exit_code == 0, after.output
    assert json.loads(after.output)["status"] == "determined"


def test_release_fee_delay_and_partial_fill_jointly_reconcile(runtime_factory):
    """真实部分成交、迟到报价、冻结费率变更和发布切换在同一日志区间精确对平。"""
    import pytest
    from replay.driver import (
        ReplayAccount,
    )
    from replay.multifactor import (
        RegisteredMultiFactorCore,
    )
    from test_event_clock_parity import timing

    from qrs.brokers.contracts import BrokerOrderRequest
    from qrs.deployment.observation.shadow_diff import replay_recorded_shadow
    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

    rt = runtime_factory(
        RegisteredMultiFactorCore(k=1, buffer=0),
        commission_bps="10",
        commission_schedule=[
            {
                "effective_at": (AT + timedelta(seconds=50)).isoformat(),
                "commission_bps": "20",
            }
        ],
    )
    broker = rt.session.broker
    for symbol in rt.symbols:
        broker.process_quote(quote(symbol))
    rt.decide(
        features={
            "scores": {"A": 2, "B": 1},
            "timing": timing().model_dump(mode="json"),
        },
        input_version="release-one-input",
        available_at=AT,
        decision_id="first",
    )
    rt.clock.advance(AT + timedelta(seconds=10))
    for symbol in rt.symbols:
        broker.process_quote(
            quote(symbol, at=rt.clock.now(), volume=4 if symbol == "A" else None)
        )
    assert rt.activate()[0].filled_quantity == 4
    rt.clock.advance(AT + timedelta(seconds=45))
    broker.process_quote(quote("A", price=103, at=AT + timedelta(seconds=11), volume=0))
    broker.process_quote(quote("B", at=rt.clock.now()))
    rt.activate()
    with pytest.raises(ValueError, match="stale_quote"):
        rt.session.submit_order(
            BrokerOrderRequest(
                client_order_id="late-rejected",
                symbol="A",
                side="buy",
                quantity=1,
                order_type="market",
            )
        )
    rt.cancel_pending("release_transition")
    rt.record_execution()
    rt.clock.advance(AT + timedelta(seconds=46))
    manifest = rt.session.manifest.model_copy(update={"release_id": "release-two"})
    session = BrokerDeploymentSession(
        rt.session.settings, manifest, broker, clock=rt.clock
    )
    session.connect()
    with pytest.raises(RuntimeError, match="写入者"):
        session.arm(confirm=True)
    rt.session.disconnect()
    session.connect()

    def recover(journal, switching):
        """从原事件日志恢复且核对在途计划已结束。"""
        nonlocal second
        assert switching and journal == rt.store.config.release_id
        second = ReplayAccount(
            RegisteredMultiFactorCore(k=2, buffer=0),
            session,
            rt.store,
            symbols=rt.symbols,
        )
        assert not second.pending

    second = None
    session.arm(
        confirm=True, switch_from=rt.session.manifest.release_id, recover=recover
    )
    second.decide(
        features={
            "scores": {"A": 0, "B": 2},
            "timing": timing(rt.clock.now()).model_dump(mode="json"),
        },
        input_version="release-two-input",
        available_at=rt.clock.now(),
        decision_id="second",
    )
    rt.clock.advance(AT + timedelta(seconds=56))
    broker.process_quote(quote("A", price=103, at=rt.clock.now()))
    broker.process_quote(quote("B", at=rt.clock.now()))
    second.activate()
    rt.clock.advance(AT + timedelta(seconds=57))
    broker.process_quote(quote("A", price=104, at=rt.clock.now()))
    broker.process_quote(quote("B", price=105, at=rt.clock.now()))
    second.activate()
    report = replay_recorded_shadow(rt.store)
    assert report["status"] == "determined"
    assert report["releases"] == ["frozen-core", "release-two"]
    assert Decimal(report["components"]["fee_and_financing_drift"]) == Decimal("-1.4")
    assert Decimal(report["components"]["timing_and_slippage_drift"]) != 0
    assert sum(map(Decimal, report["components"].values())) == Decimal(
        report["total_difference"]
    )
    assert abs(Decimal(report["components"]["unexplained_residual"])) < Decimal("1e-20")


pytestmark = pytest.mark.usefixtures("replay_strategy")


def test_web_reads_only_saved_report(tmp_path, monkeypatch):
    """按网页入口读取不同期间的已有报告，核对事件数及证据缺口。"""
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from qrs.api.app import create_app
    from qrs.config import Settings
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.deployment.observation import shadow_diff
    from qrs.storage.event_journal import EventJournal

    settings = Settings(tmp_path / "backend", tmp_path / "storage")
    settings.ensure_directories()
    monkeypatch.setattr(
        Deployments,
        "get",
        lambda self, id: SimpleNamespace(
            strategy_id="synthetic" if id == "example" else None, currency="USD"
        ),
    )

    def forbid_replay(*args, **kwargs):
        """浏览已有报告时不允许创建回放。"""
        pytest.fail("网页读取启动了回放")

    monkeypatch.setattr(shadow_diff, "replay_recorded_shadow", forbid_replay)
    identity = JournalIdentity(
        deployment_id="example", release_id="r1", strategy_id="synthetic", created_at=AT
    )
    directory = Deployments(settings).directory("example") / "journals" / "r1"
    store = EventJournal(identity, directory)
    with TestClient(create_app(settings)) as client:
        url = "/api/deployments/example/shadow-diff"
        assert (
            client.get("/api/deployments/observer/shadow-diff").json()["status"]
            == "not_applicable"
        )
        assert client.get(url).json()["status"] == "missing_report"
        store.append(
            "shadow_diff",
            {"status": "undeterminable", "reason": "missing_frozen_input"},
        )
        assert client.get(url).json()["reason"] == "missing_frozen_input"
        components = dict.fromkeys(shadow_diff.COMPONENTS, "0")
        components["unexplained_residual"] = "1.25"
        store.append(
            "shadow_diff",
            dict(
                status="determined",
                components=components,
                total_difference="1.25",
                scope_start=AT.isoformat(),
                scope_end=(AT + timedelta(days=1)).isoformat(),
            ),
        )
        report = client.get(url).json()
        assert (
            report["scope_start"],
            report["currency"],
            report["total_difference"],
        ) == (AT.isoformat(), "USD", "1.25")
        assert len(store.load_events()) == 2
        store.append(
            "shadow_diff",
            dict(status="determined", components=components, total_difference="2.00"),
        )
        assert client.get(url).status_code == 409
        assert len(store.load_events()) == 3
