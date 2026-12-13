"""把冻结的连续市场事实变成可用行情，四小时窗口先校验 UTC 网格，再用 VN.py 原生聚合。"""

from dataclasses import replace
from datetime import UTC

import numpy as np
import pandas as pd
from vnpy_portfoliostrategy.backtesting import BacktestingEngine

from qrs.data.quality.continuous_grid import STEPS, continuous_starts
from qrs.experiment.backtest.engines.vnpy.adapter import CapturingBacktestingEngine
from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.object import BarData
from vnpy.trader.utility import BarGenerator


def confirmed_bars(frame, *, start, end, frequency, symbols, as_of):
    """严格验证全体标的覆盖，只交付完整、按时收盘的周期。四小时输入固定来自一小时。"""
    source = "1h" if frequency == "4h" else frequency
    dates = continuous_starts(start, end, source)
    windows = continuous_starts(start, end, frequency)
    if (
        as_of.utcoffset() is None
        or pd.Timestamp(as_of) < windows[-1] + STEPS[frequency]
    ):
        raise ValueError("包含未收盘窗口")
    ordered = frame.sort_values(["symbol", "timestamp"])
    expected = pd.MultiIndex.from_product([sorted(symbols), dates])
    if (
        not symbols
        or len(set(symbols)) != len(symbols)
        or not pd.MultiIndex.from_frame(ordered[["symbol", "timestamp"]]).equals(
            expected
        )
    ):
        raise ValueError("UTC 行情缺口、重复或窗口错位，禁止沿前收撮合")
    if not (
        ordered.timestamp.eq(ordered.bar_start)
        & ordered.bar_end.eq(ordered.timestamp + STEPS[source])
        & ordered.available_at.eq(ordered.bar_end)
    ).all():
        raise ValueError("行情跨度错误或迟到，不能回填历史决策")
    prices = ordered[["open", "high", "low", "close"]]
    if (
        not np.isfinite(prices).all().all()
        or (prices <= 0).any().any()
        or not (
            prices.min(axis=1).eq(prices.low) & prices.max(axis=1).eq(prices.high)
        ).all()
    ):
        raise ValueError("行情价格不合法")
    if "volume" in ordered and (
        not np.isfinite(ordered.volume).all() or (ordered.volume < 0).any()
    ):
        raise ValueError("行情成交量不合法")
    if frequency != "4h":
        return ordered.reset_index(drop=True)
    result = []
    for symbol, data in ordered.groupby("symbol", sort=True):
        completed = []
        generator = BarGenerator(
            lambda _: None, 4, completed.append, interval=Interval.HOUR
        )
        for row in data.itertuples():
            bar = BarData(
                symbol=symbol,
                exchange=Exchange.LOCAL,
                interval=Interval.HOUR,
                datetime=row.timestamp.to_pydatetime().astimezone(UTC),
                gateway_name="BINANCE",
                open_price=row.open,
                high_price=row.high,
                low_price=row.low,
                close_price=row.close,
                volume=getattr(row, "volume", 0),
                turnover=getattr(row, "amt", 0),
            )
            generator.on_hour_bar(bar)
        for idx, (at, bar) in enumerate(zip(windows, completed, strict=True)):
            if at != bar.datetime:
                raise ValueError("原生聚合起点错误")
            record = dict(
                symbol=symbol,
                timestamp=at,
                bar_start=at,
                bar_end=at + STEPS[frequency],
                available_at=at + STEPS[frequency],
                open=bar.open_price,
                high=bar.high_price,
                low=bar.low_price,
                close=bar.close_price,
            )
            if "volume" in data:
                record.update(
                    volume=bar.volume,
                    amt=bar.turnover,
                    trade_count=int(data.iloc[idx * 4 : idx * 4 + 4].trade_count.sum()),
                )
            result.append(record)
    return pd.DataFrame(result)


def read_continuous(registry, ref, *, topic, frequency, symbols, start, end, as_of):
    """核对数据池冻结合同，禁止直接把目录的四小时数据当作原生小时输入。"""
    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.research.input import frozen_feed_contract

    definition, _ = frozen_feed_contract(registry.settings, ref, require_research=False)
    source = "1h" if frequency == "4h" else frequency
    if (
        definition.provider,
        definition.topic,
        definition.frequency,
        definition.calendar,
        definition.currency,
        definition.timezone,
        definition.time_basis,
    ) != ("binance", topic, source, "24/7", "USDT", "UTC", "bar_start"):
        raise ValueError("冻结行情市场、计价币或时钟不符")
    feed, rev = ref.split("@")
    frame = read_feed_frame(
        registry, feed, rev, symbols=symbols, start=start, end_exclusive=end
    )
    return confirmed_bars(
        frame, start=start, end=end, frequency=frequency, symbols=symbols, as_of=as_of
    )


class SpotEngine(CapturingBacktestingEngine):
    """复用原生组合引擎。收盘后信号等待下一可交易开盘，只以开盘快照判断成交。"""

    decision_calendar = "24/7"
    decision_timezone = "UTC"

    def __init__(self):
        """记录盘中实际可知的现金和权益。"""
        super().__init__()
        self.observations = []

    def strategy_context(self, bars):
        """提供收盘确认、真实决策时刻及严格后继开盘。"""
        self.execution_times = {
            b.datetime: self.datetime + 2 * self.step for b in bars.values()
        }
        context = super().strategy_context(bars)
        return context.model_copy(
            update={
                "available_at": self.datetime + self.step,
                "portfolio": context.portfolio.model_copy(update={"currency": "USDT"}),
            }
        )

    def validate_target_timing(self, timing):
        """委托只可在信号之后的首个开盘尝试。"""
        if timing.effective_at != self.execution_times[timing.signal_at]:
            raise ValueError("连续交易目标不在首个未来开盘")

    def send_order(self, strategy, *args, **kwargs):
        """委托记录使用信号时刻，禁止写成已过去的本根开盘。"""
        if strategy._target_timing.effective_at not in self.dts:
            self.output("目标生效时刻超出回放区间，未发委托")
            return []
        before = self.datetime
        self.datetime = strategy._target_timing.signal_at
        try:
            return super().send_order(strategy, *args, **kwargs)
        finally:
            self.datetime = before

    def cross_limit_order(self):
        """不把已过去的开盘和真实零成交时段交给原生撮合。"""
        # 连续交易的下一个开盘先于本次收盘后 1 秒的决策。先按收盘盯市，
        # 再向原生撮合交入这一边界的开盘价，最后由原生 new_bars 触发决策。
        self._record_close(self.datetime)
        boundary = self.datetime + self.step
        if boundary not in self.dts:
            return
        original = self.bars
        opened = {s: self.history_data[boundary, s] for s in self.vt_symbols}
        pending = self.active_limit_orders
        eligible = {
            key: order
            for key, order in pending.items()
            if self.order_timings[key].effective_at == boundary
        }
        self.active_limit_orders = {
            key: order
            for key, order in eligible.items()
            if opened[order.vt_symbol].volume > 0
        }
        self.bars = {
            s: replace(
                b,
                high_price=b.open_price,
                low_price=b.open_price,
                close_price=b.open_price,
                datetime=boundary,
                volume=0,
                turnover=0,
            )
            for s, b in opened.items()
        }
        previous = self.datetime
        self.datetime = boundary
        try:
            BacktestingEngine.cross_limit_order(self)
        finally:
            self.datetime = previous
            self.active_limit_orders = pending
            self.bars = original
        for key, order in eligible.items():
            if order.is_active():
                self.cancel_order(self.strategy, key)
            else:
                pending.pop(key, None)

    def _record_close(self, dt):
        """逐根记录本次边界成交前的收盘现金、持仓和权益。"""
        equity = self.get_decision_equity()
        market = sum(
            self.strategy.get_pos(s) * bar.close_price for s, bar in self.bars.items()
        )
        if equity - market < -1e-8 or any(
            self.strategy.get_pos(s) < -1e-12 for s in self.bars
        ):
            raise ValueError("现货出现未授权借币或负资金")
        self.observations.append(
            dict(
                at=dt + self.step,
                equity=equity,
                cash=equity - market,
                market_value=market,
            )
        )


def spot_backtest(settings, config):
    """只把真实开盘且已生效的委托送入原生撮合，按 UTC 开盘日做日终结算。"""
    from decimal import Decimal

    from qrs.data.assets.index import DataIndex
    from qrs.experiment.backtest.contracts import BacktestResult
    from qrs.experiment.backtest.engines.vnpy.adapter import (
        _apply_financing_contract,
        empty_daily_result,
        order_frame,
        position_frame,
        trade_frame,
    )
    from qrs.strategy.adapters.vnpy.factor_rank import SpotRankTemplate
    from qrs.strategy.decisions import decision_frame
    from qrs.strategy.implementations.multi_factor_rank import SpotRankParameters

    p = SpotRankParameters.model_validate(config.strategy_parameters)
    ref = config.data
    if (
        ref.instrument_mapping_revision != "binance-spot-v1"
        or ref.benchmark
        or ref.availability_policy != "reported_at"
        or config.portfolio.sizing_basis != "current_equity"
        or config.portfolio.allow_short
        or config.portfolio.allow_financing
        or p.gross_exposure > config.portfolio.max_net_exposure
        or config.cost.slippage
        or config.performance.periods_per_year != 365
        or any(
            r.tick != Decimal(str(config.execution.price_tick)) for r in p.instruments
        )
    ):
        raise ValueError(
            "现货要求当前权益、无融资、无额外滑点、365 日日结和同一价格步长"
        )
    if ref.frequency != ("1h" if p.frequency == "4h" else p.frequency) or set(
        ref.symbols
    ) != {r.pair for r in p.instruments}:
        raise ValueError("策略频率、规格与冻结输入不一致")
    identity = f"{ref.feed_id or ref.dataset_id}@{ref.revision}"
    data = read_continuous(
        DataIndex(settings),
        identity,
        topic="spot",
        frequency=p.frequency,
        symbols=ref.symbols,
        start=str(ref.start),
        end=str(ref.end_exclusive),
        as_of=pd.Timestamp.now(tz="UTC"),
    )
    step = STEPS[p.frequency]
    rules = {r.pair: r for r in p.instruments}
    vt = [r.identity + ".LOCAL" for r in p.instruments]
    engine = SpotEngine()
    engine.step = step
    engine.input_identity = identity
    engine.set_parameters(
        vt_symbols=vt,
        interval=Interval.DAILY if ref.frequency == "1d" else Interval.HOUR,
        start=data.timestamp.min(),
        end=data.bar_end.max(),
        rates=dict.fromkeys(vt, config.cost.commission_rate),
        slippages=dict.fromkeys(vt, 0),
        sizes=dict.fromkeys(vt, 1),
        priceticks={r.identity + ".LOCAL": float(r.tick) for r in p.instruments},
        capital=config.portfolio.capital,
        risk_free=config.performance.annual_risk_free_rate * 100,
    )
    engine.add_strategy(SpotRankTemplate, config.strategy_parameters)
    engine.strategy.inited = True
    engine.strategy.trading = True
    engine.strategy.on_init()
    engine.strategy.on_start()
    prices = []
    for row in data.itertuples():
        at = row.timestamp.to_pydatetime()
        bar = BarData(
            symbol=rules[row.symbol].identity,
            exchange=Exchange.LOCAL,
            datetime=(row.bar_end + pd.Timedelta(seconds=1)).to_pydatetime(),
            interval=None if p.frequency == "4h" else engine.interval,
            gateway_name="BINANCE",
            open_price=row.open,
            high_price=row.high,
            low_price=row.low,
            close_price=row.close,
            volume=row.volume,
            turnover=row.amt,
        )
        bar.extra = dict(
            bar_open_at=at,
            bar_close_at=row.bar_end,
            trigger_timing="bar_close",
            frequency=p.frequency,
        )
        engine.history_data[at, bar.vt_symbol] = bar
        engine.dts.add(at)
        if row.bar_end.hour == 0:
            prices.append(
                dict(
                    date=at.date().isoformat(), vt_symbol=bar.vt_symbol, close=row.close
                )
            )
    for at in sorted(engine.dts):
        engine.new_bars(at)
    engine.strategy.cancel_all()
    engine.strategy.on_stop()
    daily = engine.calculate_result()
    if daily is None or daily.empty:
        daily = empty_daily_result(engine)
    positions = position_frame(engine)
    equity, metrics = _apply_financing_contract(engine, daily, positions, config)
    metrics.update(
        annualization_days=365,
        currency="USDT",
        signal_time=p.frequency + " confirmed + 1s",
        fill_time="first eligible UTC open after signal",
        frequency="4h（1h 聚合）" if p.frequency == "4h" else p.frequency,
    )
    strategy = engine.strategy
    return BacktestResult(
        metrics=metrics,
        equity=equity,
        trades=trade_frame(engine),
        orders=order_frame(engine),
        positions=positions,
        signals=pd.DataFrame(strategy.signal_records),
        weights=pd.DataFrame(strategy.weight_records),
        optimizer_diagnostics=pd.DataFrame(strategy.optimizer_records),
        strategy_targets=pd.DataFrame(strategy.target_records),
        logs=engine.system_logs,
        extra_artifacts={
            "decisions.parquet": decision_frame(strategy.decision_records),
            "reference_prices.parquet": pd.DataFrame(prices),
            "intraday_equity.parquet": pd.DataFrame(engine.observations),
        },
    )
