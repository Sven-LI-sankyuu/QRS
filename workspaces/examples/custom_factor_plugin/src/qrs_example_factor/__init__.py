"""最小外部状态因子：复用价格动量内核，登记独立名称与完整研究说明。

安装后通过 qrs.factor_plugins 发现；实验冻结整个包及 resources 中的必要资源。
升级或移除安装包后，旧实验通过对应源码快照执行。
"""

from qrs.factor.definition.base import FactorRegistration
from qrs.factor.definition.registry import get_factor

FACTOR_ID = "example_momentum"


def compute(frames, parameters, context):
    """复用纯动量计算，只更换当前插件的输出身份。"""
    base = get_factor("price_momentum")
    result = base.compute(frames, parameters, context).copy()
    result["factor_id"] = FACTOR_ID
    result["factor_key"] = FACTOR_ID
    if "output_key" in result:
        result["output_key"] = FACTOR_ID
    return result


def warmup(parameters):
    """预热长度继续使用同一冻结参数模型。"""
    return get_factor("price_momentum").warmup(parameters)


def register():
    """返回单项注册，入口名称必须与稳定因子身份一致。"""
    base = get_factor("price_momentum")
    definition = base.definition.model_copy(
        update={
            "factor_id": FACTOR_ID,
            "name": "插件价格动量",
            "description": "完整历史窗口的价格收益率描述标的强弱；趋势反转时可能失效。",
            "module_path": __name__,
            "source_metadata": {
                "catalog": "custom_plugin",
                "language": "python",
                "execution_backends": ["numpy_f64"],
            },
        }
    )
    return FactorRegistration(
        definition=definition,
        parameter_model=base.parameter_model,
        compute=compute,
        warmup=warmup,
    )
