"""阶段三隔离验收夹具；所有账户、登记和日志仅写入临时目录。"""

import hashlib
from datetime import UTC, datetime

import pytest

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import BrokerQuote, BrokerSymbolSpec
from qrs.config import Settings
from qrs.data.instruments.clock import SimulationClock
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import DeploymentManifest
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
from qrs.storage.event_journal import EventJournal
from support.paths import BACKEND_ROOT
from support.replay.driver import (
    ReplayAccount,
)

AT = datetime(2024, 1, 2, 20, tzinfo=UTC)


def spec(symbol="A", **kwargs):
    """默认整股，允许验收显式覆盖合约单位。"""
    return BrokerSymbolSpec(
        symbol=symbol,
        contract_size=1,
        volume_min=1,
        volume_step=1,
        price_tick="0.01",
        currency="USD",
        **kwargs,
    )


def quote(symbol="A", price=100, at=AT, volume=None):
    """零价差报价便于独立手算。"""
    return BrokerQuote(
        symbol=symbol, bid=price, ask=price, observed_at=at, available_volume=volume
    )


@pytest.fixture
def runtime_factory(tmp_path, replay_strategy):
    """每次调用生成独立的正式模拟部署与 TradingStateStore。"""

    def build(core, *, name="paper", symbols=None, cash="1000", **parameters):
        """装配共享时钟、账户、门禁和纯策略。"""
        clock = SimulationClock(AT)
        settings = Settings(tmp_path / name / "backend", tmp_path / name / "storage")
        settings.backend_root.mkdir(parents=True)
        settings.ensure_directories()
        account_id = f"{tmp_path.name}-{name}"
        digest = hashlib.sha256(account_id.encode()).hexdigest()[:20]
        deployment = Deployment(
            deployment_id=name,
            name=name,
            strategy_id="multifactor_portfolio_core",
            environment="paper",
            account_digest=digest,
            currency="USD",
            started_at=AT,
            baseline_at=AT,
        )
        registry = Deployments(settings)
        registry.create(deployment)
        registry.transition(name, "active", "隔离验收")
        symbols = symbols or {"A": spec(), "B": spec("B")}
        broker = PaperSimBroker(
            tmp_path / name / "paper.db",
            symbols,
            initial_cash=cash,
            account_id=account_id,
            clock=clock,
            **parameters,
        )
        manifest = DeploymentManifest(
            deployment_id=name,
            strategy_id="multifactor_portfolio_core",
            release_id="frozen-core",
            account_digest=digest,
            broker={"kind": "paper_sim"},
            risk_limits={
                "max_order_notional": 1000000,
                "allow_equity_short": True,
                "max_short_exposure_fraction": 3,
                "max_net_exposure_fraction": 10,
                "max_gross_exposure_fraction": 10,
            },
            observation_only=False,
            execution_policy={"allow_order_submission": True},
        )
        session = BrokerDeploymentSession(settings, manifest, broker, clock=clock)
        session.connect()
        from qrs.deployment.controls.account_owner import change_owner

        change_owner(session, "claim", None)
        session.arm(confirm=True)
        config = JournalIdentity(
            deployment_id=name,
            release_id=manifest.release_id,
            strategy_id=manifest.strategy_id,
            created_at=AT,
        )
        store = EventJournal(
            config,
            session.registry.directory(name) / "journals" / manifest.release_id,
            clock=clock,
        )
        return ReplayAccount(core, session, store, symbols=tuple(symbols), clock=clock)

    return build


_FULL_RESEARCH = None


@pytest.fixture(scope="session")
def full_research_cases(tmp_path_factory):
    """四组真实正式研究共用一个只读结果，整个执行期间拒绝TCP网络连接。"""
    global _FULL_RESEARCH
    if _FULL_RESEARCH is None:
        import importlib.util
        from unittest.mock import patch

        from support.replay.portfolio_cases import run_stage3_cases

        root = tmp_path_factory.mktemp("stage3-formal-research")
        settings = Settings(BACKEND_ROOT, root / "storage")
        settings.ensure_directories()
        from qrs.strategy.definition.registry import STRATEGIES
        from support.replay.multifactor import _register_multifactor_portfolio_core

        with (
            patch.dict(
                STRATEGIES,
                {"multifactor_portfolio_core": _register_multifactor_portfolio_core},
            ),
            patch(
                "socket.socket.connect", side_effect=AssertionError("离线研究禁止网络")
            ),
        ):
            receipt = run_stage3_cases(
                settings,
                include_lightgbm=importlib.util.find_spec("lightgbm") is not None,
            )
        _FULL_RESEARCH = settings, receipt
    return _FULL_RESEARCH
