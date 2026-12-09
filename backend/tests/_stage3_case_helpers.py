"""阶段三正式事前登记和标准包验账夹具，使用平台 Registry 和查询服务。"""

import hashlib
import inspect
from datetime import timedelta

from qrs.brokers.contracts import BrokerQuote
from qrs.experiment.artifacts.external_registration import register_external_experiment
from qrs.experiment.backtest.engines.qrs_parity.parity_bundle import write_parity_bundle
from qrs.experiment.backtest.engines.qrs_parity.parity_runner import (
    ParityBacktestRunner,
    ReplayEvent,
)
from qrs.experiment.definition.index import Registry
from qrs.strategy.definition.core import ExecutionTimingContract, TargetDecision


class FixtureTargetCore:
    """使用冻结分数生成输入指定的目标，末次决策明确清仓。"""

    def decide(self, context):
        """每次目标具有独立、明确的下一事件执行时刻。"""
        return TargetDecision(
            weights=context.features["weights"], timing=context.features["timing"]
        )


def formal_case(runtime, *, name, weights, prices, model_paths=()):
    """登记实验后才回放，导入后沿策略目录和实验详情核对标准日终事实。"""
    at = runtime.clock.now()
    end = at + timedelta(days=1)
    plan = dict(
        schema_version="1.1",
        name=name,
        hypothesis="核对冻结纯策略核心在同一事件时钟下的成交与日终会计恒等式。",
        description="合成行情和冻结目标的工程验收；结果只支持此合成样本，不声明真实市场收益。",
        engine_id="qrs_parity",
        strategy_id="multifactor_portfolio_core",
        parameters={"k": 2, "buffer": 1},
        market="us_equity",
        symbols=list(runtime.symbols),
        timeframe="1d",
        requested_start=at.isoformat(),
        requested_end=end.isoformat(),
        time_basis="utc",
        initial_capital="1000",
        currency="USD",
        currency_decimals=8,
        cost_model={
            "execution_model": "frozen_event_limit",
            "costs": "zero_commission_zero_slippage",
        },
        native_metrics={},
        model_sha256=hashlib.sha256(
            inspect.getsource(type(runtime.core)).encode()
        ).hexdigest(),
        dataset_id="synthetic-stage3-frozen-events",
        performance={"periods_per_year": 252, "annual_risk_free_rate": 0},
    )
    registration_plan = {k: v for k, v in plan.items() if k != "native_metrics"}
    settings = runtime.session.settings
    settings.ensure_directories()
    registry = Registry(settings)
    receipt = register_external_experiment(settings, registry, registration_plan)
    assert registry.get_experiment(receipt["experiment_id"])["status"] == "registered"
    events = []
    for i, target in enumerate([weights, {}]):
        signal, active = (
            at + timedelta(seconds=30 * i),
            at + timedelta(seconds=30 * i + 10),
        )
        timing = ExecutionTimingContract(
            calendar="XNYS",
            signal_at=signal,
            quote_visible_until=signal,
            effective_at=active,
            expires_at=at + timedelta(seconds=30 * i + 29),
        )

        def quotes(moment, index=i):
            """使用冻结价表生成真实事件时刻的可见双边价。"""
            return tuple(
                BrokerQuote(
                    symbol=s,
                    bid=str(prices[index][s]),
                    ask=str(prices[index][s]),
                    observed_at=moment,
                )
                for s in runtime.symbols
            )

        events.append(
            ReplayEvent(
                signal,
                quotes(signal),
                input_version="synthetic@" + plan["model_sha256"],
                available_at=signal,
                decision_id=f"decision-{i}",
                features={"weights": target, "timing": timing.model_dump(mode="json")},
            )
        )
        events.append(ReplayEvent(active, quotes(active)))
    events.append(
        ReplayEvent(at + timedelta(seconds=45), session_date=at.date().isoformat())
    )
    folder = settings.storage_root / "case-results"
    result = ParityBacktestRunner(runtime).run(events, output=folder / "native")
    plan["native_run_id"] = runtime.store.config.deployment_id
    bundle = folder / "bundle"
    verified = write_parity_bundle(
        result,
        identity=plan,
        specs=runtime.session.broker.symbols,
        output=bundle,
        expected_sessions=[at.date().isoformat()],
        model_paths=model_paths,
    )
    assert verified.daily_equity is not None
    published = ParityBacktestRunner(runtime).publish(
        bundle, settings=settings, experiment_id=receipt["experiment_id"]
    )
    saved = registry.get_run_path(published["run_id"])
    assert saved.is_dir()
    assert (
        registry.get_run_record(published["run_id"]).experiment_id
        == receipt["experiment_id"]
    )
    assert runtime.session.broker.positions() == []
    from qrs.api.queries import QueryService

    query = QueryService(settings, registry)
    strategy = query.strategy("multifactor_portfolio_core")
    assert receipt["experiment_id"] in {
        item["experiment_id"] for item in strategy["experiments"]
    }
    detail = query.experiment(receipt["experiment_id"])
    assert detail["strategy_id"] == "multifactor_portfolio_core"
    viewed = query.run(published["run_id"])
    assert viewed["metrics"]
    import json
    import os
    import subprocess
    import sys

    command = subprocess.run(
        [
            sys.executable,
            "-m",
            "qrs.cli.app",
            "run",
            "show",
            published["run_id"],
        ],
        env=dict(os.environ, QRS_STORAGE_ROOT=str(settings.storage_root)),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(command.stdout)["run_id"] == published["run_id"]
    return dict(receipt=receipt, published=published, saved=saved, result=result)
