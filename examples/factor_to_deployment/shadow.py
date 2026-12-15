"""用历史反馈驱动无发送能力的原生排名模板，再按实际决策逐笔核对两本独立账。"""

import json
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd

from qrs.data.instruments.clock import SimulationClock
from qrs.deployment.observation.shadow_diff import closed_execution_diff
from qrs.experiment.backtest.contracts import vnpy_order_side
from qrs.strategy.definition.core import StrategyContext, TargetDecision


def same_conditions(inputs, expected, run, parameters):
    """沿用正式模板到仓位出口。历史原值与持续逐时重算各自从行情开始。"""
    from vnpy.trader.constant import Exchange, Interval
    from vnpy.trader.object import BarData

    from qrs.strategy.adapters.vnpy.factor_rank import FactorRankTemplate

    positions = pd.read_parquet(run / "positions.parquet")
    accounts = pd.read_parquet(run / "equity.parquet").set_index("date")
    weights = pd.read_parquet(run / "weights.parquet")
    symbols = sorted(positions.vt_symbol.unique())
    clock = SimulationClock(pd.Timestamp(inputs[0]["decision"]["available_at"]))
    checked = []
    restored = False

    def check_timing(timing):
        """影子只验证当时意图，不等待、不发送。"""
        if timing.signal_at != clock.now() or timing.effective_at <= clock.now():
            raise ValueError("影子意图与历史时钟不一致")

    def template():
        """截断在原生调仓调用点，保留模板的全部目标计算。"""
        strategy = FactorRankTemplate(
            SimpleNamespace(validate_target_timing=check_timing),
            "shadow",
            symbols,
            parameters,
        )
        strategy.trading = True
        strategy.rebalance_portfolio = lambda bars: None
        return strategy

    strategy = template()
    for index, item in enumerate(inputs):
        decision = item["decision"]
        at = pd.Timestamp(decision["signal_at"])
        clock.advance(at)
        bars = {
            s + ".SMART": BarData(
                symbol=s,
                exchange=Exchange.SMART,
                datetime=at,
                interval=Interval.DAILY,
                gateway_name="QRS",
                close_price=b["close"],
                open_price=b["open"],
                low_price=b["low"],
                high_price=b["high"],
                volume=b["volume"],
            )
            for s, b in decision["features"]["bars"].items()
        }
        held = (
            positions[positions.date.eq(at.date())]
            .set_index("vt_symbol")
            .position.to_dict()
        )
        if index == len(inputs) // 2:
            if not any(held.values()):
                raise ValueError("样例恢复点缺少持仓")
            state = json.loads(json.dumps(strategy.factor_state))
            strategy = template()
            strategy.factor_state = state
            restored = True
        account = accounts.loc[at.date()]
        row = expected.get(at.isoformat())
        if row is None:
            context = StrategyContext(
                decision_at=at,
                available_at=at,
                input_version=decision["input_version"],
                portfolio=dict(
                    equity=account.balance,
                    cash=account.cash,
                    available_funds=account.cash,
                    quantities=held,
                    currency="USD",
                ),
                quotes={},
            )
        else:
            context = StrategyContext.model_validate_json(row.context_json)
            if (
                context.portfolio.quantities != held
                or abs(float(context.portfolio.equity) - account.balance) > 1e-6
            ):
                raise ValueError("历史决策和成交后反馈不一致")
        strategy.pos_data.update(held)
        strategy.decision_context = {}
        strategy.set_input_context(context)
        before = len(strategy.optimizer_records)
        strategy.on_bars(bars)
        if (len(strategy.optimizer_records) > before) != (row is not None):
            raise ValueError("影子决策序列不一致")
        if row is None:
            continue
        actual = strategy.optimizer_records[-1]
        for k in (
            "raw_components_json",
            "processed_components_json",
            "scores_json",
            "selected_json",
        ):
            if k in actual and json.loads(actual[k]) != json.loads(getattr(row, k)):
                raise ValueError(f"同条件逐时重算不一致 {at} {k}")
        if TargetDecision.model_validate_json(
            actual["target_json"]
        ) != TargetDecision.model_validate_json(row.target_json):
            raise ValueError("同条件完整目标或有效期不一致")
        targets = (
            weights.loc[weights.datetime.eq(at)]
            .set_index("vt_symbol")
            .target_position.to_dict()
        )
        if targets and targets != dict(strategy.target_data):
            raise ValueError("同条件目标数量不一致")
        checked.append(
            dict(
                at=at.isoformat(),
                targets=dict(strategy.target_data),
                after_restart=restored,
            )
        )
    if len(checked) != len(expected) or not any(r["after_restart"] for r in checked):
        raise ValueError("缺失恢复后的决策")
    return checked


def execution_report(events, trades, orders, fills, total):
    """按原委托回查实际信号，保留两种执行时钟和价格造成的逐笔差额。"""
    signals = {
        e.payload["decision_id"]: e.payload["input_at"]
        for e in events
        if e.kind == "strategy_decision"
    }
    requests = {
        e.payload["client_id"]: e.payload for e in events if e.kind == "vnpy_submission"
    }
    history = []
    for trade in trades.itertuples():
        matches = orders.loc[orders.order_id.eq(trade.order_id)]
        if len(matches) != 1:
            raise ValueError(
                f"历史成交 {trade.trade_id} 无法唯一关联委托 {trade.order_id}"
            )
        order = matches.iloc[0]
        try:
            side = vnpy_order_side(trade.direction)
            if side != vnpy_order_side(order.direction):
                raise ValueError("委托与成交买卖方向相反")
        except ValueError as error:
            raise ValueError(
                f"历史成交 {trade.trade_id} 委托 {trade.order_id} {error}"
            ) from error
        history.append(
            dict(
                signal=pd.Timestamp(order.datetime).tz_convert("UTC").isoformat(),
                symbol=trade.vt_symbol.removesuffix(".SMART"),
                side=side,
                quantity=Decimal(str(trade.volume)),
                price=Decimal(str(trade.price)),
                commission=Decimal(0),
            )
        )
    actual = []
    for fill in fills:
        request = requests[fill.client_order_id]
        actual.append(
            dict(
                signal=signals[request["decision_id"]],
                symbol=fill.symbol,
                side=request["request"]["side"],
                quantity=abs(fill.quantity),
                price=fill.price,
                commission=fill.commission,
            )
        )
    return closed_execution_diff(history, actual, Decimal(str(total)))
