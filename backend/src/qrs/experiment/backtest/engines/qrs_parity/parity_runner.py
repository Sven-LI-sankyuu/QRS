"""按冻结事件顺序驱动通用运行器，保存原生回放事实并通过标准包绑定正式实验。"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from qrs.brokers.contracts import BrokerQuote


@dataclass(frozen=True)
class ReplayEvent:
    """行情可用时间、决策输入与日终动作由调用方明确冻结。"""

    at: datetime
    quotes: tuple[BrokerQuote, ...] = ()
    input_version: str = ""
    model_digests: tuple[str, ...] = ()
    available_at: datetime | None = None
    features: dict = field(default_factory=dict)
    decision_id: str | None = None
    session_date: str | None = None
    settle_days: int = 0
    corporate_actions: tuple[dict, ...] = ()


class ParityBacktestRunner:
    """只使用 GenericStrategyRuntimeAdapter 的决策、发送、回调和观察路径。"""

    engine_id = "qrs_parity"

    def __init__(self, runtime):
        """注入已冻结并使用 SimulationClock 的隔离模拟会话。"""
        from qrs.brokers.adapters.simulated.broker import PaperSimBroker
        from qrs.data.instruments.clock import SimulationClock

        if not isinstance(runtime.clock, SimulationClock) or not isinstance(
            runtime.session.broker, PaperSimBroker
        ):
            raise ValueError("事件回放要求 SimulationClock 和 PaperSimBroker")
        if (
            runtime.session.broker.clock is not runtime.clock
            or runtime.session.clock is not runtime.clock
        ):
            raise ValueError("回放驱动、风控和券商必须共享时钟")
        self.runtime = runtime

    def run(self, events, *, output: Path):
        """行情可见、激活、撮合回调、策略计算、日终估值，保存可审计原件。"""
        runtime = self.runtime
        broker = runtime.session.broker
        output = Path(output)
        output.mkdir(parents=True, exist_ok=False)
        daily, frozen = [], []
        for number, event in enumerate(events):
            runtime.clock.advance(event.at)
            runtime.expire_pending()
            if any(q.observed_at > event.at for q in event.quotes):
                raise ValueError("回放报价尚不可见")
            for quote in event.quotes:
                broker.process_quote(quote)
            for action in event.corporate_actions:
                broker.corporate_action(**action)
                if action.get("delist_price") is not None:
                    runtime.mark_untradable(action["symbol"], "delisting")
            # 前一阶段瞬时成交后可继续推进下一阶段；部分成交保持等待。
            for _ in range(3):
                results = runtime.activate()
                if not results or any(
                    r.state in {"open", "partially_filled"} for r in results
                ):
                    break
            if event.decision_id is not None:
                if event.available_at is None or not event.input_version:
                    raise ValueError("决策事件缺少输入版本和可知时间")
                runtime.decide(
                    features=event.features,
                    input_version=event.input_version,
                    available_at=event.available_at,
                    decision_id=event.decision_id,
                    model_digests=event.model_digests,
                )
            if event.settle_days:
                broker.settle(f"settle:{number}", days=event.settle_days)
            if event.session_date:
                snapshot = broker.save_daily_snapshot()
                daily.append(
                    dict(
                        session_date=event.session_date,
                        **snapshot.model_dump(mode="json"),
                        average_prices={
                            p.symbol: str(p.average_price) for p in broker.positions()
                        },
                        quantities={
                            p.symbol: str(p.quantity) for p in broker.positions()
                        },
                        marks={
                            s: dict(
                                bid=str(broker.latest_quote(s).bid),
                                ask=str(broker.latest_quote(s).ask),
                            )
                            for s in runtime.symbols
                        },
                    )
                )
            frozen.append(
                dict(
                    at=event.at.isoformat(),
                    quotes=[q.model_dump(mode="json") for q in event.quotes],
                    decision_id=event.decision_id,
                    input_version=event.input_version,
                    model_digests=event.model_digests,
                    available_at=event.available_at.isoformat()
                    if event.available_at
                    else None,
                    session_date=event.session_date,
                    features=event.features,
                    corporate_actions=event.corporate_actions,
                    settle_days=event.settle_days,
                )
            )
        result = dict(
            engine_id=self.engine_id,
            account_type=broker.account_type,
            result_kind="execution_backtest",
            daily=daily,
            orders=[r.model_dump(mode="json") for r in broker.order_history()],
            statements=[
                r.model_dump(mode="json")
                for r in broker.fetch_statement_entries(
                    runtime.since, runtime.clock.now() + timedelta(microseconds=1)
                )
            ],
            events=frozen,
        )
        (output / "replay.json").write_text(
            json.dumps(
                result, sort_keys=True, default=str, ensure_ascii=False, indent=2
            )
        )
        return result

    def publish(self, output, *, settings, experiment_id):
        """将已验账规范包绑定到事前冻结实验，复用现有 Run 与网页查询。"""
        from qrs.experiment.artifacts.external_bundle import import_external_bundle
        from qrs.experiment.definition.index import Registry

        return import_external_bundle(
            settings, Registry(settings), Path(output), experiment_id=experiment_id
        )
