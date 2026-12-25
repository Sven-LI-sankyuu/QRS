"""工作区双因子策略登记模板，完整调仓规则复用共同原生模板。"""

from qrs.strategy.definition.registry import get_strategy


def register():
    """登记独立策略身份；配方、原值引用和终期退出由冻结参数决定。"""
    definition, implementation, parameters = get_strategy("multi_factor_rank")
    return (
        definition.model_copy(
            update={"strategy_id": "example_factor_rank", "name": "动量与低波动组合"}
        ),
        implementation,
        parameters,
    )
