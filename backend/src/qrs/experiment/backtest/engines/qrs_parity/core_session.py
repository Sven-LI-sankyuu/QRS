"""用实验自己的账户、模拟时钟和事件目录驱动纯策略回放。"""

from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.orders.session import AccountOrderSession
from qrs.brokers.risk.limits import AccountRiskLimits
from qrs.brokers.risk.stop import KillSwitchStore
from qrs.data.instruments.clock import SimulationClock
from qrs.storage.event_journal import EventJournal
from qrs.strategy.runtime.driver import GenericStrategyRuntimeAdapter


class ReplayConfig(BaseModel):
    """绑定原生运行身份、决策核心、事件起点与金额限额。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    run_id: str = Field(min_length=1)
    strategy_id: str = Field(min_length=1)
    created_at: AwareDatetime
    risk_limits: AccountRiskLimits


def core_replay_session(
    core, *, native_run_id, strategy_id, at, symbols, capital, directory
):
    """在全新实验目录创建本地模拟账户，并对每笔回放订单执行账户风控。"""
    directory = Path(directory)
    config = ReplayConfig(
        run_id=native_run_id,
        strategy_id=strategy_id,
        created_at=at,
        risk_limits=AccountRiskLimits(
            max_order_notional=capital,
            max_quote_age_seconds=300,
            max_gross_exposure_fraction=2,
            max_net_exposure_fraction=2,
            max_daily_loss_fraction=0.5,
            max_drawdown_fraction=0.5,
        ),
    )
    directory.mkdir(parents=True, exist_ok=False)
    clock = SimulationClock(at)
    broker = PaperSimBroker(
        directory / "paper.sqlite3",
        symbols,
        initial_cash=capital,
        account_id=native_run_id,
        clock=clock,
    )
    broker.connect()

    def authorize(request, now):
        """模拟订单只在已连接的实验账户上执行。"""
        if not broker.health().healthy:
            raise PermissionError("replay_account_disconnected")

    session = AccountOrderSession(
        broker,
        clock=clock,
        limits=config.risk_limits,
        kill_switch=KillSwitchStore(directory / "risk.sqlite3", clock=clock),
        timezone=ZoneInfo("America/New_York"),
        authorize=authorize,
    )
    session.armed = True
    session.check_account_risk(broker.account_snapshot())
    journal = EventJournal(config, directory / "journal", clock=clock)
    return GenericStrategyRuntimeAdapter(
        core,
        session,
        journal,
        symbols=tuple(symbols),
        clock=clock,
        execution_identity={"strategy_id": strategy_id, "native_run_id": native_run_id},
    )
