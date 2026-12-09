"""最小外部策略：同一目标权重核心服务回测和 PaperSimBroker 模拟账户。

策略只消费当时可知分数；选取、缓冲和目标转换全部复用已有平台实现。
模拟券商由部署清单装配，策略无需复制下单、费用和停单逻辑。
"""

from qrs.strategy.definition.registry import get_strategy
from qrs.strategy.implementations.multifactor_portfolio_core import (
    MultiFactorCoreParameters,
    RegisteredMultiFactorCore,
)

STRATEGY_ID = "example_portfolio"


class ExamplePortfolio(RegisteredMultiFactorCore):
    """继承 TargetWeightCore 合同，沿用完整可冻结的构造与状态。"""

    def __init__(self, k=5, buffer=1):
        """完整校验容量与缓冲参数，研究与部署共同使用。"""
        super().__init__(k=k, buffer=buffer)


def register():
    """复用公共策略合同，插件只登记自己的可执行核心与研究说明。"""
    definition = get_strategy("multifactor_portfolio_core")[0].model_copy(
        update={
            "strategy_id": STRATEGY_ID,
            "name": "插件多因子缓冲组合",
            "description": (
                "按当时可知的因子分数保留缓冲排名内持仓，补足固定组合容量。"
                "目标在下一可执行时刻成交；排名反转和费用可能削弱收益。"
            ),
        }
    )
    return definition, ExamplePortfolio, MultiFactorCoreParameters
