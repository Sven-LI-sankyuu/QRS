"""登记统一横截面核心；因子分数为冻结输入，容量与缓冲为策略参数。"""

from pydantic import BaseModel, ConfigDict, Field

from qrs.strategy.composition.cross_sectional import (
    MultiFactorPortfolioCore,
    TopKBufferConstructor,
)


class MultiFactorCoreParameters(BaseModel):
    """完整冻结组合容量及缓冲排名带宽。"""

    model_config = ConfigDict(extra="forbid")
    k: int = Field(default=5, gt=0, description="组合最大持仓标的数，停牌仓占用容量。")
    buffer: int = Field(default=1, ge=0, description="旧仓可以保留的额外排名范围。")


class RegisteredMultiFactorCore(MultiFactorPortfolioCore):
    """无引擎依赖的已登记多因子目标核心。"""

    def __init__(self, k=5, buffer=1):
        """使用同一参数合同创建研究、回放和部署核心。"""
        parameters = MultiFactorCoreParameters(k=k, buffer=buffer)
        self.parameters = parameters
        super().__init__(TopKBufferConstructor(parameters.k, parameters.buffer))

    def dump_config(self):
        """提供跨进程受控重算所需的完整构造参数。"""
        return self.parameters.model_dump(mode="json")


def _register_multifactor_portfolio_core():
    """统一核心登记，正式执行使用冻结事件回放和标准包验账。"""
    from qrs.contracts import RunMode
    from qrs.strategy.definition.contracts import (
        StrategyBusinessFamily,
        StrategyCompatibility,
        StrategyDefinition,
        StrategyFunctionalKind,
    )

    return (
        StrategyDefinition(
            strategy_id="multifactor_portfolio_core",
            strategy_business_family=StrategyBusinessFamily.PREMIA,
            name="统一多因子缓冲组合",
            description="消费当时可知的冻结因子分数，保留缓冲排名内旧仓，再按分数及代码补足固定容量，停牌仓保留实际数量；完整目标在下一可执行时刻分阶段先减仓再开仓，报价过期、约束无解或输入不可知时停止。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            compatibility=StrategyCompatibility(
                markets=["us_equity", "crypto"],
                asset_types=["equity", "crypto"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=[
                "PIT 因子分数和输入版本",
                "冻结执行日历、报价和成本模型",
            ],
            default_parameters=MultiFactorCoreParameters().model_dump(mode="json"),
            backtest_engines=("fixture_replay",),
        ),
        RegisteredMultiFactorCore,
        MultiFactorCoreParameters,
    )
