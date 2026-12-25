"""外部策略插件示例，给现行多因子排名策略提供独立身份和选股参数。"""

from qrs.strategy.definition.registry import get_strategy


def register():
    """复用平台的参数校验与双端交易模板，只声明组合默认选股规则。"""
    definition, implementation, parameters = get_strategy("multi_factor_rank")
    defaults = {**definition.default_parameters, "top_n": 5, "rank_buffer": 1}
    return (
        definition.model_copy(
            update={
                "strategy_id": "example_portfolio",
                "name": "插件多因子缓冲组合",
                "description": "默认选取排名前五的标的，已有持仓可保留至第六名。",
                "default_parameters": defaults,
            }
        ),
        implementation,
        parameters,
    )
