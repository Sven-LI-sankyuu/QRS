"""扩展 VN.py PortfolioStrategy 的稀疏日内撮合能力。

候选证券的五分钟数据天然稀疏。基础引擎会为缺失证券生成前值占位 Bar，并让活动
限价单在占位 Bar 上撮合；本模块把估值占位与可成交 Bar 分开。它还提供下一根 Bar
市价单、买入触发单、保护性止损和盈利限价，成交、订单、持仓与逐日盈亏继续使用
VN.py 对象和 PortfolioStrategy 账本。
入场触发单保留最后有效 Bar 的成交机会；该 Bar 处理完成后释放未成交的到期单，
使策略能够在同次回调中为下一段有效窗口提交新候选。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from math import isfinite
from typing import Any, Literal

from qrs.experiment.backtest.engines.vnpy.adapter import CapturingBacktestingEngine
from vnpy.trader.constant import Direction, Offset, Status
from vnpy.trader.object import BarData, OrderData, TradeData


@dataclass
class ScheduledMarketOrder:
    """保存只允许在指定真实 Bar 或下一真实 Bar 成交的市价意图。"""

    order: OrderData
    earliest_at: datetime
    timing: Literal["exact", "next_actual"]
    reason: str
    expires_at: datetime | None = None


@dataclass
class TriggerOrder:
    """保存保护性止损或盈利限价的触发价格和业务原因。"""

    order: OrderData
    trigger_price: float
    reason: str
    triggered: bool = False


@dataclass
class EntryStopOrder:
    """保存只在指定真实Bar区间内有效的多头买入触发单。"""

    order: OrderData
    trigger_price: float
    earliest_at: datetime
    expires_at: datetime
    reason: str


@dataclass(frozen=True)
class EntryCondition:
    """保存尚未定仓的软件观察条件；它没有订单、股数或资金预留。"""

    vt_symbol: str
    trigger_price: float
    earliest_at: datetime
    expires_at: datetime


class SparseIntradayBacktestingEngine(CapturingBacktestingEngine):
    """只在证券真实 Bar 上撮合，并保留 VN.py 的组合账户结算。"""

    def __init__(self) -> None:
        """初始化稀疏撮合状态和独立的自定义订单簿。"""
        super().__init__()
        self.actual_vt_symbols: set[str] = set()
        self.scheduled_market_orders: dict[str, ScheduledMarketOrder] = {}
        self.entry_stops: dict[str, EntryStopOrder] = {}
        self.entry_conditions: dict[str, EntryCondition] = {}
        self.protective_stops: dict[str, TriggerOrder] = {}
        self.profit_targets: dict[str, TriggerOrder] = {}
        self.custom_orders: dict[str, OrderData] = {}
        self.valuation_prices: dict[datetime, dict[str, float]] = {}
        self.session_close_dates: dict[datetime, date] = {}
        self.history_by_datetime: dict[datetime, dict[str, BarData]] = {}
        self.intraday_observations: list[dict] = []
        self.matching_bars: dict[str, BarData] = {}

    def add_history_bar(self, bar: BarData) -> None:
        """同时登记兼容 VN.py 的历史键和按时刻稀疏索引。"""
        key = (bar.datetime, bar.vt_symbol)
        if key in self.history_data:
            raise ValueError(f"重复历史Bar: {bar.vt_symbol} {bar.datetime}")
        self.dts.add(bar.datetime)
        self.history_data[key] = bar
        self.history_by_datetime.setdefault(bar.datetime, {})[bar.vt_symbol] = bar

    def _ensure_sparse_history_index(self) -> None:
        """为旧注入调用补建按时刻索引，避免每分钟扫描全部证券。"""
        indexed = sum(len(bars) for bars in self.history_by_datetime.values())
        if indexed == len(self.history_data):
            return
        rebuilt: dict[datetime, dict[str, BarData]] = {}
        for (moment, vt_symbol), bar in self.history_data.items():
            rebuilt.setdefault(moment, {})[vt_symbol] = bar
        self.history_by_datetime = rebuilt

    def add_clock(self, moment: datetime) -> None:
        """登记无成交也必须执行的策略时钟，不合成可撮合行情。"""
        if moment.tzinfo is None:
            raise ValueError("策略时钟必须包含时区")
        self.dts.add(moment)

    def add_session_close(
        self,
        moment: datetime,
        session_date: date,
        prices: dict[str, float],
    ) -> None:
        """加入不可交易的日线收盘估值与策略决策时刻。"""
        if moment.tzinfo is None:
            raise ValueError("会话收盘时刻必须包含时区")
        if moment in self.session_close_dates:
            raise ValueError(f"重复会话收盘时刻: {moment}")
        self.session_close_dates[moment] = session_date
        self.valuation_prices[moment] = dict(prices)
        self.dts.add(moment)

    def _new_order(
        self,
        vt_symbol: str,
        direction: Direction,
        offset: Offset,
        price: float,
        volume: int,
        reason: str,
    ) -> OrderData:
        """创建标准 VN.py OrderData，并登记业务原因。"""
        if volume <= 0:
            raise ValueError("订单数量必须为正整数")
        if vt_symbol not in self.vt_symbols:
            raise ValueError(f"订单证券不在引擎范围: {vt_symbol}")
        symbol, exchange = vt_symbol.rsplit(".", maxsplit=1)
        from vnpy.trader.constant import Exchange

        self.limit_order_count += 1
        order = OrderData(
            symbol=symbol,
            exchange=Exchange(exchange),
            orderid=str(self.limit_order_count),
            direction=direction,
            offset=offset,
            price=float(price),
            volume=volume,
            status=Status.SUBMITTING,
            datetime=self.datetime,
            gateway_name=self.gateway_name,
        )
        self.custom_orders[order.vt_orderid] = order
        decision_id = getattr(self.strategy, "current_decision_id", None)
        if decision_id:
            self.order_decisions[order.vt_orderid] = decision_id
        order.extra = {"processing_reason": reason}
        return order

    def _strategy_callback(self, name, value):
        """每个原生回调独立记录依据，后续事件不能继承上次解释。"""
        identity = (
            getattr(value, "vt_tradeid", None)
            or getattr(value, "vt_orderid", None)
            or self.datetime.isoformat()
        )
        self.strategy.current_decision_id = None
        self.strategy.decision_context = {
            "decision_at": self.datetime,
            "available_at": self.datetime,
            "input_event_id": f"{name}:{identity}:{self.datetime.isoformat()}",
            "input_version": getattr(self, "input_identity", None),
        }
        try:
            getattr(self.strategy, name)(value)
        finally:
            self.strategy.current_decision_id = None
            self.strategy.decision_context = {}

    def send_scheduled_market_order(
        self,
        vt_symbol: str,
        direction: Direction,
        offset: Offset,
        volume: int,
        earliest_at: datetime,
        timing: Literal["exact", "next_actual"],
        reason: str,
        expires_at: datetime | None = None,
    ) -> str:
        """提交精确下一 Bar 或下一真实 Bar 开盘成交的订单。"""
        if earliest_at.tzinfo is None:
            raise ValueError("计划成交时刻必须包含时区")
        if expires_at is not None:
            if expires_at.tzinfo is None:
                raise ValueError("订单过期时刻必须包含时区")
            if expires_at < earliest_at:
                raise ValueError("订单过期时刻不得早于计划成交时刻")
        order = self._new_order(vt_symbol, direction, offset, 0.0, volume, reason)
        self.scheduled_market_orders[order.vt_orderid] = ScheduledMarketOrder(
            order, earliest_at, timing, reason, expires_at
        )
        return order.vt_orderid

    def send_protective_stop(
        self,
        vt_symbol: str,
        volume: int,
        stop_price: float,
        reason: str = "initial_stop",
    ) -> str:
        """提交多头持仓的卖出保护性止损。"""
        if stop_price <= 0:
            raise ValueError("保护性止损价格必须为正")
        order = self._new_order(
            vt_symbol, Direction.SHORT, Offset.CLOSE, stop_price, volume, reason
        )
        self.protective_stops[order.vt_orderid] = TriggerOrder(
            order, stop_price, reason
        )
        return order.vt_orderid

    def send_entry_stop(
        self,
        vt_symbol: str,
        volume: int,
        trigger_price: float,
        earliest_at: datetime,
        expires_at: datetime,
        reason: str = "entry",
    ) -> str:
        """提交只在给定真实Bar区间内有效的多头买入触发单。"""
        if trigger_price <= 0:
            raise ValueError("买入触发价格必须为正")
        if earliest_at.tzinfo is None or expires_at.tzinfo is None:
            raise ValueError("买入触发单时刻必须包含时区")
        if expires_at <= earliest_at:
            raise ValueError("买入触发单过期时刻必须晚于生效时刻")
        order = self._new_order(
            vt_symbol,
            Direction.LONG,
            Offset.OPEN,
            trigger_price,
            volume,
            reason,
        )
        self.entry_stops[order.vt_orderid] = EntryStopOrder(
            order,
            trigger_price,
            earliest_at,
            expires_at,
            reason,
        )
        return order.vt_orderid

    def watch_entry_condition(
        self,
        condition_id: str,
        vt_symbol: str,
        trigger_price: float,
        earliest_at: datetime,
        expires_at: datetime,
    ) -> None:
        """登记未定仓买点；同分钟触价按登记先后处理，不推测分钟内顺序。"""
        if not condition_id or condition_id in self.entry_conditions:
            raise ValueError("软件入场条件身份为空或重复")
        if vt_symbol not in self.vt_symbols:
            raise ValueError("软件入场条件证券不在引擎范围")
        if not isfinite(trigger_price) or trigger_price <= 0:
            raise ValueError("软件入场条件价格必须为有限正数")
        if earliest_at.tzinfo is None or expires_at.tzinfo is None:
            raise ValueError("软件入场条件时刻必须包含时区")
        if earliest_at < self.datetime or expires_at <= earliest_at:
            raise ValueError("软件入场条件不能早于决策且窗口须非空")
        self.entry_conditions[condition_id] = EntryCondition(
            vt_symbol, trigger_price, earliest_at, expires_at
        )

    def cancel_entry_condition(self, condition_id: str, reason: str) -> None:
        """结束观察并保存策略事件；未定仓条件不会伪装成撤单。"""
        if self.entry_conditions.pop(condition_id, None) is not None:
            self.strategy.on_entry_condition_end(condition_id, reason)

    @staticmethod
    def _entry_window(bar: BarData, start: datetime, end: datetime) -> bool:
        """瞬时事件按左闭右开匹配。结束标记的价格范围必须完整落在条件窗口内。"""
        extra = bar.extra or {}
        if "bar_open_at" not in extra and "bar_close_at" not in extra:
            return start <= bar.datetime < end
        if not {"bar_open_at", "bar_close_at"} <= extra.keys():
            raise ValueError("入场分钟缺少起止时刻")
        opened = datetime.fromisoformat(extra["bar_open_at"])
        closed = datetime.fromisoformat(extra["bar_close_at"])
        if (
            not opened.tzinfo
            or not closed.tzinfo
            or opened >= closed
            or closed != bar.datetime
        ):
            raise ValueError("入场分钟起止与结束标签不一致")
        return start <= opened and closed <= end

    def _cross_entry_conditions(self, bars: dict[str, BarData]) -> None:
        """首次真实触价后请求定仓，逐笔按标准VN.py订单和账本成交。"""
        for condition_id, condition in list(self.entry_conditions.items()):
            if self.datetime > condition.expires_at:
                self.cancel_entry_condition(condition_id, "condition_expired")
                continue
            bar = bars.get(condition.vt_symbol)
            if (
                self.datetime < condition.earliest_at
                or bar is None
                or not self._entry_window(
                    bar, condition.earliest_at, condition.expires_at
                )
                or bar.high_price < condition.trigger_price
            ):
                continue
            price = max(condition.trigger_price, bar.open_price)
            self.entry_conditions.pop(condition_id)
            orderid = self.strategy.prepare_entry_condition(condition_id, price)
            if orderid is None:
                continue
            funded = self.entry_stops.get(orderid)
            if (
                funded is None
                or funded.order.vt_symbol != condition.vt_symbol
                or funded.trigger_price != condition.trigger_price
                or funded.earliest_at < condition.earliest_at
                or funded.expires_at > condition.expires_at
                or not self._entry_window(bar, funded.earliest_at, funded.expires_at)
            ):
                raise RuntimeError("软件入场条件返回的已定仓订单不匹配")
            if not self._entry_fill_allowed(funded.order, price):
                continue
            self.entry_stops.pop(orderid)
            self._fill(funded.order, price, funded.reason)

    def send_profit_target(
        self,
        vt_symbol: str,
        volume: int,
        target_price: float,
        reason: str = "partial_profit_target",
    ) -> str:
        """提交多头持仓的卖出盈利限价。"""
        if target_price <= 0:
            raise ValueError("盈利目标价格必须为正")
        order = self._new_order(
            vt_symbol, Direction.SHORT, Offset.CLOSE, target_price, volume, reason
        )
        self.profit_targets[order.vt_orderid] = TriggerOrder(
            order, target_price, reason
        )
        return order.vt_orderid

    def cancel_custom_order(self, vt_orderid: str) -> None:
        """取消仍活动的自定义订单并向策略回报状态。"""
        books = (
            self.scheduled_market_orders,
            self.entry_stops,
            self.protective_stops,
            self.profit_targets,
        )
        found = False
        for book in books:
            found = book.pop(vt_orderid, None) is not None or found
        if not found:
            return
        order = self.custom_orders[vt_orderid]
        order.status = Status.CANCELLED
        self._strategy_callback("update_order", order)

    def replace_stop_volume(self, vt_orderid: str, volume: int) -> None:
        """在部分止盈后把现有保护性止损数量缩减为剩余仓位。"""
        trigger = self.protective_stops.get(vt_orderid)
        if trigger is None:
            raise ValueError(f"活动保护性止损不存在: {vt_orderid}")
        if volume <= 0 or volume >= trigger.order.volume:
            raise ValueError("替换后的止损数量必须为正且小于原数量")
        trigger.order.volume = volume

    def _notify_pending(self, order: OrderData) -> None:
        """在首次处理前发送未成交状态。"""
        if order.status is Status.SUBMITTING:
            order.status = Status.NOTTRADED
            self._strategy_callback("update_order", order)

    def _fill(
        self, order: OrderData, price: float, reason: str, *, quantity=None
    ) -> None:
        """按本次增量生成原生成交。委托的已成交字段始终累计。"""
        self._notify_pending(order)
        remaining = order.volume - order.traded
        amount = remaining if quantity is None else quantity
        if not 0 < amount <= remaining:
            raise ValueError("成交增量超过剩余委托")
        order.traded += amount
        order.status = (
            Status.ALLTRADED if order.traded == order.volume else Status.PARTTRADED
        )
        self._strategy_callback("update_order", order)
        self.trade_count += 1
        trade = TradeData(
            symbol=order.symbol,
            exchange=order.exchange,
            orderid=order.orderid,
            tradeid=str(self.trade_count),
            direction=order.direction,
            offset=order.offset,
            price=float(price),
            volume=amount,
            datetime=self.datetime,
            gateway_name=self.gateway_name,
        )
        trade.extra = {"processing_reason": reason}
        bar = self.matching_bars.get(order.vt_symbol)
        if (
            bar
            and (bar.extra or {}).get("bar_open_at")
            and (bar.extra or {}).get("bar_close_at")
        ):
            trade.extra.update(
                execution_bar_open_at=bar.extra["bar_open_at"],
                execution_bar_close_at=bar.extra["bar_close_at"],
                time_precision="bar",
            )
        self.trades[trade.vt_tradeid] = trade
        self._strategy_callback("update_trade", trade)

    def _entry_fill_allowed(self, order: OrderData, price: float) -> bool:
        """在开仓成交前调用策略的可选跳空预算检查。"""
        if order.offset is not Offset.OPEN:
            return True
        callback = getattr(self.strategy, "allow_entry_fill", None)
        if callback is None:
            return True
        allowed = callback(order, float(price))
        if not isinstance(allowed, bool):
            raise TypeError("allow_entry_fill 必须返回 bool")
        if not allowed:
            order.extra = {
                **(order.extra or {}),
                "processing_reason": "entry_gap_budget_rejected",
            }
            self.cancel_custom_order(order.vt_orderid)
        return allowed

    def _cross_scheduled_markets(self, bars: dict[str, BarData]) -> None:
        """按精确时刻或下一真实 Bar 开盘撮合计划市价单。"""
        for vt_orderid, scheduled in list(self.scheduled_market_orders.items()):
            order = scheduled.order
            self._notify_pending(order)
            if (
                scheduled.expires_at is not None
                and self.datetime > scheduled.expires_at
            ):
                self.cancel_custom_order(vt_orderid)
                continue
            if self.datetime < scheduled.earliest_at:
                continue
            bar = bars.get(order.vt_symbol)
            if scheduled.timing == "exact" and self.datetime > scheduled.earliest_at:
                self.cancel_custom_order(vt_orderid)
                continue
            if bar is None:
                continue
            if not self._entry_fill_allowed(order, bar.open_price):
                continue
            self._match_market(scheduled, bar)
            if order.status == Status.ALLTRADED:
                self.scheduled_market_orders.pop(vt_orderid, None)

    def _match_market(self, scheduled, bar):
        """分钟假设按计划允许的第一根实有开盘价成交。"""
        self._fill(scheduled.order, bar.open_price, scheduled.reason)

    def _cross_protective_stops(self, bars: dict[str, BarData]) -> None:
        """用真实 Bar 触发多头止损，向下跳空按开盘价成交。"""
        for vt_orderid, trigger in list(self.protective_stops.items()):
            order = trigger.order
            self._notify_pending(order)
            bar = bars.get(order.vt_symbol)
            if bar is not None:
                self._match_protection(trigger, bar)
                if order.status == Status.ALLTRADED:
                    self.protective_stops.pop(vt_orderid, None)

    def _match_protection(self, trigger, bar):
        """分钟假设只使用本根价格范围，跳空取开盘价。"""
        if bar.low_price <= trigger.trigger_price:
            self._fill(
                trigger.order,
                min(trigger.trigger_price, bar.open_price),
                trigger.reason,
            )

    def _cross_entry_stops(self, bars: dict[str, BarData]) -> None:
        """用真实Bar撮合买入触发单，向上跳空时按开盘价成交。"""
        for vt_orderid, trigger in list(self.entry_stops.items()):
            order = trigger.order
            self._notify_pending(order)
            if self.datetime > trigger.expires_at:
                self.cancel_custom_order(vt_orderid)
                continue
            if self.datetime < trigger.earliest_at:
                continue
            bar = bars.get(order.vt_symbol)
            if (
                bar is None
                or not self._entry_window(bar, trigger.earliest_at, trigger.expires_at)
                or bar.high_price < trigger.trigger_price
            ):
                continue
            price = max(trigger.trigger_price, bar.open_price)
            if not self._entry_fill_allowed(order, price):
                continue
            self.entry_stops.pop(vt_orderid, None)
            self._fill(order, price, trigger.reason)

    def _cross_profit_targets(self, bars: dict[str, BarData]) -> None:
        """止损未触发时用真实 Bar 撮合多头盈利限价。"""
        for vt_orderid, trigger in list(self.profit_targets.items()):
            order = trigger.order
            self._notify_pending(order)
            bar = bars.get(order.vt_symbol)
            if bar is None or bar.high_price < trigger.trigger_price:
                continue
            self.profit_targets.pop(vt_orderid, None)
            price = max(trigger.trigger_price, bar.open_price)
            self._fill(order, price, trigger.reason)

    def cross_limit_order(self) -> None:
        """让基础限价单只看到当前时间片的真实证券 Bar。"""
        deferred = {
            key: order
            for key, order in self.active_limit_orders.items()
            if order.vt_symbol not in self.actual_vt_symbols
        }
        for key in deferred:
            self.active_limit_orders.pop(key)
        try:
            super().cross_limit_order()
        finally:
            self.active_limit_orders.update(deferred)

    def new_bars(
        self,
        dt: datetime,
        supplied_bars: dict[str, BarData] | None = None,
    ) -> None:
        """撮合预算先按当前开盘估值，完成撮合后按收盘价形成新决策。"""
        self.datetime = dt
        bars = (
            supplied_bars
            if supplied_bars is not None
            else self.history_by_datetime.get(dt, {})
        )
        self.matching_bars = bars
        self.bars.update(
            {
                symbol: replace(bar, close_price=bar.open_price)
                for symbol, bar in bars.items()
            }
        )
        for vt_symbol, close in self.valuation_prices.get(dt, {}).items():
            previous = self.bars.get(vt_symbol)
            if previous is None:
                continue
            self.bars[vt_symbol] = BarData(
                symbol=previous.symbol,
                exchange=previous.exchange,
                datetime=dt,
                open_price=close,
                high_price=close,
                low_price=close,
                close_price=close,
                gateway_name=previous.gateway_name,
            )

        self.actual_vt_symbols = set(bars)
        try:
            self._cross_protective_stops(bars)
            self._cross_scheduled_markets(bars)
            self._cross_entry_stops(bars)
            self._cross_entry_conditions(bars)
            self._cross_protective_stops(bars)
            self._cross_profit_targets(bars)
            self.cross_limit_order()
        finally:
            self.bars.update(bars)
        for vt_orderid, trigger in list(self.entry_stops.items()):
            if self.datetime >= trigger.expires_at:
                self.cancel_custom_order(vt_orderid)
        for condition_id, condition in list(self.entry_conditions.items()):
            if self.datetime >= condition.expires_at:
                self.cancel_entry_condition(condition_id, "condition_expired")
        self._strategy_callback("on_bars", bars)
        if dt in self.session_close_dates:
            callback = getattr(self.strategy, "on_session_close", None)
            if callback is None:
                raise RuntimeError("日内策略缺少 on_session_close 回调")
            self._strategy_callback("on_session_close", self.session_close_dates[dt])
        if self.strategy.inited:
            self.update_daily_close(self.bars, dt)
            if bars or self.valuation_prices.get(dt):
                snapshot = self.account_snapshot()
                self.intraday_observations.append(
                    {
                        "at": dt.isoformat(),
                        "equity": snapshot["equity"],
                        "cash": snapshot["cash"],
                        "market_value": snapshot["equity"] - snapshot["cash"],
                        "net_position": next(iter(snapshot["positions"].values()))
                        if len(self.vt_symbols) == 1
                        else None,
                    }
                )

    def run_backtesting(self) -> None:
        """从第一根 Bar 开始交易，策略预热由冻结日线输入提供。"""
        self._ensure_sparse_history_index()
        self.strategy.on_init()
        self.strategy.inited = True
        self.strategy.on_start()
        self.strategy.trading = True
        for dt in sorted(self.dts):
            try:
                self.new_bars(dt)
            except Exception:
                import traceback

                self.output("触发异常，回测终止")
                self.output(traceback.format_exc())
                return
        self.strategy.on_stop()
        self.output("历史数据回放结束")

    def run_streaming_backtesting(
        self,
        bar_batches: Iterable[tuple[datetime, dict[str, BarData]]],
    ) -> None:
        """顺序消费稀疏 Bar 批次，避免大型分钟样本全部常驻对象内存。"""
        if self.history_data or self.history_by_datetime:
            raise RuntimeError("流式回放不能与预载历史Bar混用")
        known_symbols = set(self.vt_symbols)
        clock_moments = iter(sorted(self.dts))
        next_clock = next(clock_moments, None)
        previous: datetime | None = None
        self.strategy.on_init()
        self.strategy.inited = True
        self.strategy.on_start()
        self.strategy.trading = True
        try:
            for moment, bars in bar_batches:
                if moment.tzinfo is None:
                    raise ValueError("流式Bar时刻必须包含时区")
                if previous is not None and moment <= previous:
                    raise ValueError("流式Bar批次必须按严格递增时刻排列")
                unexpected = set(bars) - known_symbols
                if unexpected:
                    raise ValueError(f"流式Bar包含未知证券: {sorted(unexpected)}")
                while next_clock is not None and next_clock < moment:
                    self.new_bars(next_clock, {})
                    next_clock = next(clock_moments, None)
                self.new_bars(moment, bars)
                if next_clock == moment:
                    next_clock = next(clock_moments, None)
                previous = moment
            while next_clock is not None:
                self.new_bars(next_clock, {})
                next_clock = next(clock_moments, None)
        except Exception:
            import traceback

            self.output("触发异常，回测终止")
            self.output(traceback.format_exc())
            return
        self.strategy.on_stop()
        self.output("历史数据回放结束")

    def get_all_orders(self) -> list[OrderData]:
        """合并基础限价单和日内自定义订单。"""
        return [*super().get_all_orders(), *self.custom_orders.values()]

    def get_order_reason(self, vt_orderid: str) -> str | None:
        """返回原生订单保存的处理结果。"""
        order = self.custom_orders.get(vt_orderid) or self.limit_orders.get(vt_orderid)
        return (order.extra or {}).get("processing_reason") if order else None

    def get_trade_reason(self, vt_tradeid: str) -> str | None:
        """返回原生成交保存的执行处理原因。"""
        trade = self.trades.get(vt_tradeid)
        return (trade.extra or {}).get("processing_reason") if trade else None

    def account_snapshot(self) -> dict[str, Any]:
        """返回当前权益、现金、总敞口和持仓，供风险定仓使用。"""
        positions = {
            symbol: int(self.strategy.get_pos(symbol)) for symbol in self.vt_symbols
        }
        cash = float(self.capital)
        for trade in self.trades.values():
            signed = (
                trade.volume if trade.direction is Direction.LONG else -trade.volume
            )
            cash -= signed * trade.price * self.sizes[trade.vt_symbol]
            cash -= (
                abs(trade.volume * trade.price * self.sizes[trade.vt_symbol])
                * self.rates[trade.vt_symbol]
            )
            cash -= (
                abs(trade.volume)
                * self.sizes[trade.vt_symbol]
                * self.slippages[trade.vt_symbol]
            )
        market_values = {
            symbol: positions[symbol]
            * self.bars[symbol].close_price
            * self.sizes[symbol]
            for symbol in self.vt_symbols
            if positions[symbol] and symbol in self.bars
        }
        return {
            "cash": cash,
            "market_value": sum(market_values.values()),
            "gross_exposure": sum(abs(value) for value in market_values.values()),
            "equity": cash + sum(market_values.values()),
            "positions": positions,
        }
