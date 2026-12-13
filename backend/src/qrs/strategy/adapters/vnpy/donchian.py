"""将 VN.py 的日线切片和目标订单连接到独立的 Donchian 决策规则。"""

from qrs.strategy.adapters.vnpy.targets import AuditedTargetStrategy
from qrs.strategy.implementations.donchian_breakout import DonchianBreakoutStrategy


class DonchianEngineStrategy(AuditedTargetStrategy):
    """引擎负责仓位换算、下单、成交与记录。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    entry_window = 20
    exit_window = 10
    price_add = 0.0
    decision_summary = "按当时通道突破状态更新目标仓位"
    parameters = [
        "capital",
        "gross_exposure",
        "entry_window",
        "exit_window",
        "price_add",
    ]
    variables = ["bar_count", "channel_state"]

    def __init__(self, strategy_engine, strategy_name, vt_symbols, setting):
        """将引擎合并后的参数传入策略。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.decision = DonchianBreakoutStrategy(
            **{key: getattr(self, key) for key in self.parameters}
        )
        self.bar_count = 0

    def on_bars(self, bars):
        """保留原引擎交易时段、完整切片和整数股审计口径。"""
        if not self.trading:
            return
        if set(bars) != set(self.vt_symbols):
            raise ValueError("Donchian 调仓切片不完整")
        weights = self.decision.weights(
            {s: (b.high_price, b.low_price, b.close_price) for s, b in bars.items()}
        )
        self.bar_count += 1
        if weights is not None:
            if len(self.vt_symbols) == 1:
                self.decision_context["indicators"] = [
                    dict(
                        key=key,
                        name=label,
                        metric=label,
                        parameters=dict(window=period),
                    )
                    for key, label, period in (
                        ("entry", "入场通道", self.decision.parameters.entry_window),
                        ("exit", "退出通道", self.decision.parameters.exit_window),
                    )
                ]
                self.decision_context["context_metrics"] = (
                    self.decision.last_context_metrics[self.vt_symbols[0]]
                )
            self.apply_weights(
                bars,
                {s: float(w) for s, w in weights.items()},
                "donchian_breakout_target",
            )

    @property
    def channel_state(self):
        """将窗口和持仓信号纳入原生变量恢复。"""
        return self.decision.dump_state()

    @channel_state.setter
    def channel_state(self, state):
        """恢复与历史端相同的已消费价格。"""
        self.decision.load_state(state)
