"""登记公开通道策略，在工作区使用独立身份复用同一回测与交易核心。"""

from qrs.strategy.definition.registry import get_strategy


def register():
    """固定业务身份、策略说明、执行类和参数合同。"""
    definition, implementation, parameters = get_strategy("donchian_breakout")
    return (
        definition.model_copy(
            update={"strategy_id": "example_channel", "name": "工作区通道突破"}
        ),
        implementation,
        parameters,
    )
