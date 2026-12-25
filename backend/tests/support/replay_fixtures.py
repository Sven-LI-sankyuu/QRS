"""阶段三隔离验收夹具；所有账户、登记和日志仅写入临时目录。"""

import hashlib
from datetime import UTC, datetime, timedelta

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import BrokerQuote, BrokerSymbolSpec
from qrs.brokers.orders.intent import OrderIntent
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


class ManagedCore:
    """四股入场，部分成交后保护，显式撤保护再平仓。"""

    def quote_symbols(self, features):
        """此样本只消费一只股票的报价。"""
        return ("A",)

    def on_order(self, fact, *, at):
        """计数可检验重启是否重复投递旧终态。"""
        self.order_reports += 1
        return ()

    def __init__(self):
        """初始化确定性策略状态。"""
        self.quantity = 0
        self.stop = None
        self.count = 0
        self.order_reports = 0

    def dump_state(self):
        """保存全部可恢复字段。"""
        return vars(self).copy()

    def load_state(self, state):
        """恢复字段。"""
        if state:
            vars(self).update(state)

    def on_bar(self, context):
        """入场与退出均由外部可知事件决定。"""
        at = context.decision_at
        base = dict(
            symbol="A",
            quantity=4,
            effective_at=at + timedelta(seconds=1),
            expires_at=at + timedelta(seconds=40),
        )
        if context.features["kind"] == "buy":
            return [
                OrderIntent(
                    **base,
                    client_order_id="buy",
                    side="buy",
                    order_type="limit",
                    limit_price=100,
                )
            ]
        if context.features["kind"] == "trim":
            previous, self.stop = self.stop, "trim-stop"
            return [
                OrderIntent(
                    **dict(base, quantity=2),
                    client_order_id=self.stop,
                    side="sell",
                    order_type="stop",
                    stop_price=95,
                    reduce_only=True,
                    time_in_force="gtc",
                    action="replace",
                    target_client_order_id=previous,
                ),
                OrderIntent(
                    **dict(base, quantity=2),
                    client_order_id="trim",
                    side="sell",
                    order_type="market",
                    reduce_only=True,
                    after_client_order_ids=(self.stop,),
                ),
            ]
        if context.features["kind"] == "exit":
            base["quantity"] = self.quantity
            return [
                OrderIntent(
                    **base,
                    client_order_id="cancel",
                    side="sell",
                    order_type="stop",
                    stop_price=95,
                    reduce_only=True,
                    action="cancel",
                    target_client_order_id=self.stop,
                ),
                OrderIntent(
                    **base,
                    client_order_id="exit",
                    side="sell",
                    order_type="market",
                    reduce_only=True,
                    after_client_order_ids=("cancel",),
                ),
            ]
        return []

    def on_fill(self, entry, *, at):
        """每笔买入追加保护，改单总量包含原票已成交部分。"""
        self.quantity += int(entry.quantity)
        if entry.quantity < 0:
            return []
        self.count += 1
        previous, self.stop = self.stop, "stop-" + str(self.count)
        return [
            OrderIntent(
                client_order_id=self.stop,
                symbol="A",
                side="sell",
                quantity=self.quantity,
                order_type="stop",
                stop_price=95,
                reduce_only=True,
                time_in_force="gtc",
                effective_at=at + timedelta(microseconds=1),
                expires_at=at + timedelta(seconds=100 if previous else 10),
                action="replace" if previous else "submit",
                target_client_order_id=previous,
            )
        ]


def _require_isolation(root, settings, manifest, ledger, gateway):
    """创建任何目录、锁或数据库前，用实际解析器核对回放的所有写入位置。"""
    from types import SimpleNamespace

    from qrs.brokers.accounts.ownership import owner_file
    from qrs.config import get_settings
    from qrs.deployment.observation.broker_observation import account_database

    root = root.resolve(strict=True)
    current = get_settings(read_only=True)
    owner = owner_file(SimpleNamespace(settings=settings, manifest=manifest))
    state = account_database(settings, manifest)
    paths = [
        current.storage_root,
        current.runtime_root,
        settings.backend_root,
        settings.storage_root,
        settings.runtime_root,
        owner,
        owner.with_suffix(".lock"),
        ledger,
        state,
        state.with_suffix(".writer.lock"),
    ]
    if current.workspace_root is not None:
        paths.append(current.workspace_root)
    if gateway is not None:
        from qrs.brokers.adapters.ibkr.ibkr_session import gateway_directory

        directory = gateway_directory(gateway)
        paths.extend(
            directory / f"market-subscription-quota.{ext}" for ext in ("json", "lock")
        )
        paths.append(directory / f"client-{gateway.client_id}.lock")
    for path in paths:
        if not path.resolve().is_relative_to(root) or (
            path.is_file() and path.stat().st_nlink > 1
        ):
            raise ValueError(f"回放写入路径未隔离：{path}")


def runtime_factory(tmp_path, replay_strategy):
    """每次调用生成独立的正式模拟部署与 TradingStateStore。"""

    def build(
        core,
        *,
        name="paper",
        gateway=None,
        symbols=None,
        cash="1000",
        strategy_id="multifactor_portfolio_core",
        **parameters,
    ):
        """装配共享时钟、账户、门禁和纯策略。"""
        clock = SimulationClock(AT)
        settings = Settings(tmp_path / name / "backend", tmp_path / name / "storage")
        account_id = f"{tmp_path.name}-{name}"
        digest = hashlib.sha256(account_id.encode()).hexdigest()[:20]
        deployment = Deployment(
            deployment_id=name,
            name=name,
            strategy_id=strategy_id,
            environment="paper",
            account_digest=digest,
            currency="USD",
            started_at=AT,
            baseline_at=AT,
        )
        manifest = DeploymentManifest(
            deployment_id=name,
            strategy_id=strategy_id,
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
        ledger = tmp_path / name / "paper.db"
        _require_isolation(tmp_path, settings, manifest, ledger, gateway)
        settings.backend_root.mkdir(parents=True)
        settings.ensure_directories()
        registry = Deployments(settings)
        registry.create(deployment)
        registry.transition(name, "active", "隔离验收")
        symbols = symbols or {"A": spec(), "B": spec("B")}
        broker = PaperSimBroker(
            ledger,
            symbols,
            initial_cash=cash,
            account_id=account_id,
            clock=clock,
            **parameters,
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
