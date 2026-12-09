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
