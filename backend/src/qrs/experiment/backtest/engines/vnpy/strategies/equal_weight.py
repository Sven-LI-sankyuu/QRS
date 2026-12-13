"""实现用于打通多标的日线链路的等权买入持有策略。

策略在首个可交易 Bar 上按初始资金和总敞口计算每只股票的整数目标股数，随后通过
VN.py PortfolioStrategy 的目标仓位调仓接口发单，并保存目标信号供 Run 工件审计。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from vnpy.trader.object import BarData

from qrs.strategy.adapters.vnpy.targets import AuditedTargetStrategy

DESCRIPTION = """等额买入并持有固定标的，提供透明基准并验证回测链路。

策略首次收到可交易行情时，把初始资金中的总敞口平均分配给全部声明标的，转换为整数目标股数，再交给公共执行边界发单。首次配置完成后保持目标，不进行定期再平衡。资金、成本、合约单位和执行条件由具体实验冻结。

等额配置便于核对每个标的对账户的贡献，并供其他研究比较共同资产范围的持有表现。它依赖该标的范围的市场表现；集中下跌会直接传入账户，整数股数、成本和订单成交条件也会影响实际权益。固定当前成分股的样本仍含幸存者偏差。"""


class EqualWeightParameters(BaseModel):
    """校验等权买入持有策略参数。"""

    model_config = ConfigDict(extra="forbid")

    capital: float = Field(
        gt=0,
        description=("账户初始资金，使用数据集声明的计价货币，由冻结的组合配置提供。"),
    )
    gross_exposure: float = Field(
        gt=0,
        le=1,
        description=(
            "目标总敞口与资金基数的比例，由冻结的组合配置提供；资金基数按"
            " portfolio.sizing_basis 选择初始资金"
            "或当前权益，实际持仓还受策略规则与整股成交约束。"
        ),
    )
    price_add: float = Field(
        default=0.0,
        ge=0,
        description=(
            "下单限价相对当前价格的偏移，单位为报价货币；买单加偏移、卖单"
            "减偏移，成交价格仍由执行引擎确定。"
        ),
    )


class EqualWeightBuyHoldStrategy(AuditedTargetStrategy):
    """在所有可用标的之间等额分配资金并持有。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    price_add = 0.0
    allocated: bool = False
    decision_summary = "首次按初始资金等额买入全部声明标的，随后保持目标股数"

    parameters = ["capital", "gross_exposure", "price_add"]
    variables = ["allocated"]

    def on_init(self) -> None:
        """记录初始化，不额外消耗预热数据。"""
        self.write_log("等权买入持有策略初始化")

    def on_start(self) -> None:
        """记录策略进入可交易阶段。"""
        self.write_log("等权买入持有策略启动")

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """首次收到完整切片时生成整数目标仓位并调仓。"""
        if not self.trading or self.allocated:
            return
        weight = self.gross_exposure / len(self.vt_symbols)
        self.apply_weights(
            bars,
            {vt_symbol: weight for vt_symbol in self.vt_symbols},
            "equal_weight_target",
        )
        self.allocated = True
