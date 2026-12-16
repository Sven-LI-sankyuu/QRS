"""把公开均线距离计算登记为组合配方使用的可冻结工作区因子。"""

from pydantic import Field

from qrs.factor.definition.base import FactorDefinition, FactorRegistration
from qrs.factor.library.classic.moving_average import (
    MovingAverageDistanceParameters,
    compute_moving_average_distance,
)


class Window(MovingAverageDistanceParameters):
    """指定完整的均线窗口。"""

    window: int = Field(
        default=30, ge=2, le=504, description="简单移动平均使用的交易日数"
    )


def warmup(parameters):
    """当前交易日包含在窗口中。"""
    return parameters.window - 1


def register():
    """保留配方约定的公式、单位和可知时间。"""
    return FactorRegistration(
        definition=FactorDefinition(
            factor_id="moving_average_distance",
            name="均线距离",
            description="以收盘价相对简单移动平均线的偏离衡量趋势强弱。",
            formula="close / mean(close, window) - 1",
            direction="positive",
            primary_kind="state",
            tags=dict(source=["market"], theme=["trend"], method=["rolling"]),
            data_requirements=["date", "close"],
            field_units={"close": "adjusted_price"},
            output_unit="ratio",
            time_rule="窗口内全部收盘价已知后可用",
            default_parameters={"window": 30},
            module_path=__name__,
            source_metadata={
                "catalog": "custom_plugin",
                "language": "python",
                "execution_backends": ["numpy_f64"],
            },
        ),
        parameter_model=Window,
        compute=compute_moving_average_distance,
        warmup=warmup,
    )
