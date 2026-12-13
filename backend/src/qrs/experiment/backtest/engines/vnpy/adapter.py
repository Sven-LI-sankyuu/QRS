"""把版本化 Yahoo 日线转换为 VN.py PortfolioStrategy 回测输入。

该模块只做平台合同与 VN.py 对象的转换，订单撮合、成交、持仓和逐日盈亏全部由
VN.py 的 BacktestingEngine 完成。
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

import pandas as pd
from vnpy_portfoliostrategy.backtesting import BacktestingEngine

from qrs.experiment.backtest.contracts import BacktestResult
from qrs.experiment.definition.contracts import ResolvedRunConfig
from qrs.strategy.definition.registry import get_strategy
from vnpy.trader.constant import Direction, Exchange, Interval
from vnpy.trader.object import BarData


class CapturingBacktestingEngine(BacktestingEngine):  # type: ignore[misc]
    """捕获 VN.py 系统输出，保证 CLI 的标准输出可以保持结构化。"""

    def __init__(self) -> None:
        """初始化回测引擎和系统日志。"""
        super().__init__()
        self.system_logs: list[str] = []
        self.order_decisions: dict[str, str] = {}

    def send_order(self, strategy, *args, **kwargs):
        """只保存原生委托与当前决策的关联，不改变原生订单。"""
        orders = super().send_order(strategy, *args, **kwargs)
        decision_id = getattr(strategy, "current_decision_id", None)
        if decision_id:
            self.order_decisions.update(dict.fromkeys(orders, decision_id))
        return orders

    def new_bars(self, dt):
        """每个原生行情回调清理旧解释，撮合继续交给原生引擎。"""
        self.strategy.current_decision_id = None
        self.strategy.decision_context = {}
        try:
            super().new_bars(dt)
        finally:
            self.strategy.current_decision_id = None
            self.strategy.decision_context = {}

    def output(self, msg: object) -> None:
        """把引擎输出保存到 Run 工件。"""
        self.system_logs.append(str(msg))

    def get_decision_equity(self) -> float:
        """按决策时已成交事实和当前收盘价计算股票账户权益。"""
        cash = float(self.capital)
        positions = {symbol: 0.0 for symbol in self.vt_symbols}
        for trade in self.trades.values():
            signed_volume = (
                trade.volume if trade.direction == Direction.LONG else -trade.volume
            )
            positions[trade.vt_symbol] = (
                positions.get(trade.vt_symbol, 0.0) + signed_volume
            )
            cash -= signed_volume * trade.price * self.sizes[trade.vt_symbol]
            cash -= (
                abs(trade.volume * trade.price * self.sizes[trade.vt_symbol])
                * self.rates[trade.vt_symbol]
            )
            cash -= (
                abs(trade.volume)
                * self.sizes[trade.vt_symbol]
                * self.slippages[trade.vt_symbol]
            )
        market_value = sum(
            position * self.bars[symbol].close_price * self.sizes[symbol]
            for symbol, position in positions.items()
            if symbol in self.bars
        )
        return float(cash + market_value)


def standard_bar_to_vnpy(row: dict[str, Any]) -> BarData:
    """把一行标准 Bar 确定性转换为 VN.py BarData。"""
    if str(row["exchange"]) != Exchange.SMART.value:
        raise ValueError(f"当前 VN.py 适配器不支持交易所: {row['exchange']}")
    moment = pd.Timestamp(row["datetime"])
    if moment.tzinfo is None:
        raise ValueError("标准 Bar datetime 必须包含时区")
    return BarData(
        symbol=str(row["source_symbol"]),
        exchange=Exchange.SMART,
        datetime=moment.to_pydatetime(),
        interval=Interval.DAILY,
        volume=float(row["volume"]),
        turnover=float(row["turnover"]) if pd.notna(row["turnover"]) else 0.0,
        open_interest=float(row["open_interest"]),
        open_price=float(row["open"]),
        high_price=float(row["high"]),
        low_price=float(row["low"]),
        close_price=float(row["close"]),
        gateway_name=str(row["source_id"]).upper(),
    )


def vnpy_bar_values(bar: BarData) -> dict[str, object]:
    """提取可往返核对的 VN.py BarData 公共字段。"""
    return {
        "source_symbol": bar.symbol,
        "vt_symbol": bar.vt_symbol,
        "exchange": bar.exchange.value,
        "datetime": bar.datetime,
        "interval": bar.interval.value if bar.interval else None,
        "open": bar.open_price,
        "high": bar.high_price,
        "low": bar.low_price,
        "close": bar.close_price,
        "volume": bar.volume,
        "turnover": bar.turnover,
        "open_interest": bar.open_interest,
    }


def _inject_history(
    engine: CapturingBacktestingEngine, frames: dict[str, pd.DataFrame]
) -> None:
    """把已审计 DataFrame 转为 VN.py BarData 并注入历史缓存。"""
    for symbol, frame in frames.items():
        if "available_at" in frame:
            available = pd.to_datetime(frame["available_at"], utc=True, errors="raise")
            decision = pd.to_datetime(frame["datetime"], utc=True, errors="raise")
            # 当前日线引擎按市场收盘回放，不能把迟到行情换成当时可知的价格。
            invalid = available.isna() | decision.isna() | available.ne(decision)
            if invalid.any():
                index = invalid[invalid].index[0]
                raise ValueError(
                    f"日线回放可用时刻无法与收盘对齐: {symbol} "
                    f"available_at={available.loc[index]} close={decision.loc[index]}"
                )
        vt_symbols = frame["vt_symbol"].astype(str).unique().tolist()
        if len(vt_symbols) != 1:
            raise ValueError(f"{symbol} 标准 Bar 的 vt_symbol 不唯一")
        vt_symbol = vt_symbols[0]
        for raw_row in frame.to_dict(orient="records"):
            row = {str(key): value for key, value in raw_row.items()}
            bar = standard_bar_to_vnpy(row)
            bar_datetime = bar.datetime
            engine.dts.add(bar_datetime)
            engine.history_data[(bar_datetime, vt_symbol)] = bar
    if len(engine.dts) < 3:
        raise RuntimeError("VN.py 回测至少需要三个交易日：初始化、下单和成交各需一天")


def trade_frame(engine: CapturingBacktestingEngine) -> pd.DataFrame:
    """把 VN.py 成交对象转换为公共表格。"""
    rows = [
        {
            "trade_id": trade.vt_tradeid,
            "order_id": trade.vt_orderid,
            "datetime": trade.datetime,
            "vt_symbol": trade.vt_symbol,
            "direction": trade.direction.value,
            "offset": trade.offset.value,
            "price": trade.price,
            "volume": trade.volume,
            "processing_reason": (trade.extra or {}).get("processing_reason"),
            "decision_id": engine.order_decisions.get(trade.vt_orderid),
            "execution_bar_open_at": (trade.extra or {}).get("execution_bar_open_at"),
            "execution_bar_close_at": (trade.extra or {}).get("execution_bar_close_at"),
            "time_precision": (trade.extra or {}).get("time_precision"),
        }
        for trade in engine.get_all_trades()
    ]
    return pd.DataFrame(
        rows,
        columns=[
            "trade_id",
            "order_id",
            "datetime",
            "vt_symbol",
            "direction",
            "offset",
            "price",
            "volume",
            "processing_reason",
            "decision_id",
            "execution_bar_open_at",
            "execution_bar_close_at",
            "time_precision",
        ],
    )


def order_frame(engine: CapturingBacktestingEngine) -> pd.DataFrame:
    """把 VN.py 委托对象转换为公共表格。"""
    rows = [
        {
            "order_id": order.vt_orderid,
            "datetime": order.datetime,
            "vt_symbol": order.vt_symbol,
            "direction": order.direction.value,
            "offset": order.offset.value,
            "price": order.price,
            "volume": order.volume,
            "traded": order.traded,
            "status": order.status.value,
            "decision_id": engine.order_decisions.get(order.vt_orderid),
            "processing_reason": (order.extra or {}).get("processing_reason"),
        }
        for order in engine.get_all_orders()
    ]
    return pd.DataFrame(
        rows,
        columns=[
            "order_id",
            "datetime",
            "vt_symbol",
            "direction",
            "offset",
            "price",
            "volume",
            "traded",
            "status",
            "decision_id",
            "processing_reason",
        ],
    )


def position_frame(engine: CapturingBacktestingEngine) -> pd.DataFrame:
    """从 VN.py 每日结算结果展开日末持仓。"""
    rows: list[dict[str, object]] = []
    for daily in engine.get_all_daily_results():
        for vt_symbol, position in daily.end_poses.items():
            rows.append(
                {
                    "date": daily.date,
                    "vt_symbol": vt_symbol,
                    "position": position,
                    "close": daily.close_prices[vt_symbol],
                    "market_value": position * daily.close_prices[vt_symbol],
                }
            )
    return pd.DataFrame(
        rows,
        columns=["date", "vt_symbol", "position", "close", "market_value"],
    )


def enrich_daily_ledger(daily: pd.DataFrame, positions: pd.DataFrame) -> pd.DataFrame:
    """补充日末持仓市值与现金，并核对账户恒等式。"""
    result = daily.reset_index()
    market_value = (
        positions.groupby("date")["market_value"].sum()
        if not positions.empty
        else pd.Series(dtype=float)
    )
    result["market_value"] = result["date"].map(market_value).fillna(0.0)
    result["cash"] = result["balance"] - result["market_value"]
    if not (
        (result["cash"] + result["market_value"] - result["balance"]).abs() <= 1e-6
    ).all():
        raise RuntimeError("逐日现金、持仓市值与账户权益无法核对")
    return result


def empty_daily_result(engine: CapturingBacktestingEngine) -> pd.DataFrame:
    """为合法无成交策略建立 VN.py 已接收日历上的零盈亏账户事实。"""
    rows = []
    for day in sorted(engine.daily_results):
        rows.append(
            {
                "date": day,
                "trade_count": 0,
                "turnover": 0.0,
                "commission": 0.0,
                "slippage": 0.0,
                "trading_pnl": 0.0,
                "holding_pnl": 0.0,
                "total_pnl": 0.0,
                "net_pnl": 0.0,
            }
        )
    if not rows:
        raise RuntimeError("VN.py 没有形成逐日账户日历")
    return pd.DataFrame(rows).set_index("date")


def _apply_financing_contract(
    engine: CapturingBacktestingEngine,
    daily: pd.DataFrame,
    positions: pd.DataFrame,
    config: ResolvedRunConfig,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """核对负现金授权，并把融资和借券日成本计入 VN.py 账户日盈亏。"""
    portfolio = config.portfolio
    if portfolio is None:
        raise RuntimeError("交易回测缺少 portfolio")
    engine.calculate_statistics(daily, output=False)
    enriched = enrich_daily_ledger(daily, positions)
    minimum_cash = float(enriched["cash"].min())
    if minimum_cash < -1e-6 and not portfolio.allow_financing:
        raise RuntimeError(
            f"跳空成交导致未授权负现金 {minimum_cash:.2f}；gap_budget_policy=reject"
        )
    if minimum_cash < -portfolio.financing_limit - 1e-6:
        raise RuntimeError(
            f"融资占用 {-minimum_cash:.2f} 超过限额 {portfolio.financing_limit:.2f}"
        )
    financing_cost = (
        enriched["cash"].clip(upper=0).abs() * portfolio.annual_financing_rate / 252
    )
    if positions.empty:
        short_value = pd.Series(dtype=float)
    else:
        short_value = (
            positions.assign(short_notional=(-positions["market_value"]).clip(lower=0))
            .groupby("date")["short_notional"]
            .sum()
        )
    borrow_rate = portfolio.annual_borrow_rate or 0.0
    borrow_cost = enriched["date"].map(short_value).fillna(0.0) * borrow_rate / 252
    daily = daily.copy()
    daily["financing_cost"] = financing_cost.to_numpy()
    daily["borrow_cost"] = borrow_cost.to_numpy()
    daily["net_pnl"] -= daily["financing_cost"] + daily["borrow_cost"]
    metrics = engine.calculate_statistics(daily, output=False)
    final = enrich_daily_ledger(daily, positions)
    final["financing_cost"] = daily["financing_cost"].to_numpy()
    final["borrow_cost"] = daily["borrow_cost"].to_numpy()
    return final, metrics


def run_portfolio_backtest(
    config: ResolvedRunConfig, frames: dict[str, pd.DataFrame]
) -> BacktestResult:
    """使用 VN.py PortfolioStrategy 执行一次日线回测并返回标准结果。"""
    if config.portfolio is None or config.cost is None or config.execution is None:
        raise RuntimeError("交易回测缺少资金、成本或执行配置")
    config.execution.require_stock_units()
    _, strategy_class, _ = get_strategy(config.strategy_id)
    from qrs.strategy.adapters.vnpy.targets import portfolio_template

    strategy_class = portfolio_template(strategy_class)
    strategy_frames = {symbol: frames[symbol] for symbol in config.data.symbols}
    symbols = [
        str(strategy_frames[symbol]["vt_symbol"].iloc[0])
        for symbol in config.data.symbols
    ]
    engine = CapturingBacktestingEngine()
    engine.set_parameters(
        vt_symbols=symbols,
        interval=Interval.DAILY,
        start=datetime.combine(config.data.start, time.min),
        end=datetime.combine(config.data.end_exclusive, time.min),
        rates={symbol: config.cost.commission_rate for symbol in symbols},
        slippages={symbol: config.cost.slippage for symbol in symbols},
        sizes={symbol: config.execution.contract_size for symbol in symbols},
        priceticks={symbol: config.execution.price_tick for symbol in symbols},
        capital=int(config.portfolio.capital),
        risk_free=(
            config.performance.annual_risk_free_rate * 100.0
            if config.performance is not None
            else 0.0
        ),
    )
    engine.add_strategy(strategy_class, config.strategy_parameters)
    engine.input_identity = (
        f"{config.data.feed_id or config.data.dataset_id}@{config.data.revision}"
    )
    engine.strategy.allow_short = config.portfolio.allow_short
    engine.strategy.max_net_exposure = config.portfolio.max_net_exposure
    engine.strategy.sizing_basis = config.portfolio.sizing_basis
    _inject_history(engine, strategy_frames)
    engine.run_backtesting()
    if any("触发异常" in line for line in engine.system_logs):
        raise RuntimeError("VN.py 策略执行失败：" + " | ".join(engine.system_logs[-3:]))
    daily = engine.calculate_result()
    if daily is None or daily.empty:
        daily = empty_daily_result(engine)
    trades = trade_frame(engine)
    strategy = engine.strategy
    from qrs.strategy.decisions import decision_frame

    signals = pd.DataFrame(
        getattr(strategy, "signal_records", []),
        columns=["datetime", "vt_symbol", "signal", "value", "reference_price"],
    )
    weights = pd.DataFrame(
        getattr(strategy, "weight_records", []),
        columns=[
            "datetime",
            "vt_symbol",
            "target_weight",
            "target_position",
            "reference_price",
            "sizing_basis",
            "sizing_equity",
            "gross_exposure",
            "net_exposure",
        ],
    )
    optimizer_diagnostics = pd.DataFrame(getattr(strategy, "optimizer_records", []))
    positions = position_frame(engine)
    equity, metrics = _apply_financing_contract(engine, daily, positions, config)
    strategy_targets = pd.DataFrame(
        getattr(strategy, "target_records", []),
        columns=[
            "decision_at",
            "effective_at",
            "strategy_id",
            "instrument_id",
            "target_weight",
            "confidence",
        ],
    )
    return BacktestResult(
        metrics=metrics,
        equity=equity,
        trades=trades,
        orders=order_frame(engine),
        positions=positions,
        signals=signals,
        weights=weights,
        optimizer_diagnostics=optimizer_diagnostics,
        strategy_targets=strategy_targets,
        logs=[*engine.system_logs, *engine.logs],
        extra_artifacts={
            "decisions.parquet": decision_frame(
                getattr(strategy, "decision_records", [])
            )
        },
    )
