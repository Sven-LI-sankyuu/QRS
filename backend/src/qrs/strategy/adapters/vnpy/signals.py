"""供原生组合模板将带时间的行情与真实订单成交回调交给共享规则。"""

from inspect import signature

from vnpy_portfoliostrategy import StrategyTemplate


class SignalPortfolio(StrategyTemplate):
    """子类声明规则工厂。两端提供显式行情输入、账户事实与执行时钟。"""

    variables = ["rule_state"]
    required_order_types = ("market",)
    requires_order_modification = False

    def __init__(self, strategy_engine, strategy_name, vt_symbols, setting):
        """只构造一份工作区规则，参数来自冻结运行。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.decision_records = []
        self.decision_context = {}
        self.current_decision_id = None
        self.rule = self.rule_factory(**setting)
        if hasattr(self, "execution_choices"):
            self.rule.bind_execution(
                strategy_engine.contract_specs, strategy_engine.execution_method
            )
        for name in ("on_bar", "quote_symbols", "load_state", "dump_state"):
            signature(getattr(self.rule, name)).bind(
                *(() if name == "dump_state" else (None,))
            )
        for name in ("on_fill", "on_order", "restore_inputs"):
            callback = getattr(self.rule, name, None)
            if callback is not None:
                signature(callback).bind(
                    None, **({} if name == "restore_inputs" else {"at": None})
                )

    @property
    def rule_state(self):
        """原生检查点同时保存规则状态。"""
        return self.rule.dump_state()

    @rule_state.setter
    def rule_state(self, state):
        """在首条新输入之前还原工作区状态。"""
        self.rule.load_state(state)

    def on_market_input(self, context):
        """两端接受同一种可知输入合同。"""
        self.decision_context.update(
            decision_at=context.decision_at,
            available_at=context.available_at,
            input_version=context.input_version,
            input_event_id=context.input_version
            + ":"
            + context.decision_at.isoformat(),
        )
        self.decision_context.update(
            {
                key: context.features[key]
                for key in (
                    "bar_open_at",
                    "bar_close_at",
                    "trigger_timing",
                    "reference_price",
                )
                if key in context.features
            }
        )
        actions = self.rule.on_bar(context)
        self._record_actions(actions, context.decision_at)

    def record_decision(self, **values):
        """允许原生模板补充实际规则已使用的解释，不重跑规则。"""
        from qrs.strategy.decisions import capture_decision

        return capture_decision(self, **values)

    def _record_actions(self, actions, at):
        """保存本次回调的判断与动作，再交给两端现有有效期控制。"""
        actions = list(actions or ())
        self.record_decision(
            decision_at=at,
            context_metrics={"委托动作数": len(actions)},
            instrument_id=self.vt_symbols[0] if len(self.vt_symbols) == 1 else None,
        )
        try:
            self.strategy_engine.stage_actions(self, actions)
        finally:
            self.current_decision_id = None

    def update_trade(self, trade):
        """原生框架先按归属更新仓位，再让规则使用逐笔事实安排保护。"""
        super().update_trade(trade)
        callback = getattr(self.rule, "on_fill", None)
        if callback is None:
            return
        fact, at = self.strategy_engine.trade_fact(trade)
        self.decision_context = dict(
            decision_at=at,
            available_at=at,
            input_event_id="fill:" + fact.entry_id,
        )
        self._record_actions(callback(fact, at=at), at)

    def update_order(self, order):
        """原生框架先更新活动订单，再按权威终态释放规则预留。"""
        super().update_order(order)
        fact, at = self.strategy_engine.order_fact(order)
        callback = getattr(self.rule, "on_order", None)
        if callback is None:
            return
        self.decision_context = dict(
            decision_at=at,
            available_at=at,
            input_event_id="order:" + fact.order_id + ":" + at.isoformat(),
        )
        self._record_actions(callback(fact, at=at), at)
