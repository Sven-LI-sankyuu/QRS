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
        self.rule = self.rule_factory(**setting)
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
        self.strategy_engine.stage_actions(self, self.rule.on_bar(context))

    def update_trade(self, trade):
        """原生框架先按归属更新仓位，再让规则使用逐笔事实安排保护。"""
        super().update_trade(trade)
        callback = getattr(self.rule, "on_fill", None)
        if callback is None:
            return
        fact, at = self.strategy_engine.trade_fact(trade)
        self.strategy_engine.stage_actions(self, callback(fact, at=at))

    def update_order(self, order):
        """原生框架先更新活动订单，再按权威终态释放规则预留。"""
        super().update_order(order)
        callback = getattr(self.rule, "on_order", None)
        if callback is None:
            return
        fact, at = self.strategy_engine.order_fact(order)
        self.strategy_engine.stage_actions(self, callback(fact, at=at))
