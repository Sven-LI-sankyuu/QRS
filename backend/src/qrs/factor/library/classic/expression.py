"""将安全面板表达式登记为标准状态因子，冻结方言、公式与完整依赖。"""

from __future__ import annotations

from typing import Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
)
from qrs.factor.engine.expression import (
    evaluate_expression,
    expression_fields,
    expression_warmup,
)

FACTOR_ID = "expression"


class ParameterModel(BaseModel):
    """冻结显式方言与安全公式，仅开放已实现的执行后端。"""

    model_config = ConfigDict(extra="forbid")
    expression: str = Field(
        default="close / Delay(close, 20) - 1", description="白名单面板表达式"
    )
    factor_language: Literal[
        "qrs_expression", "qlib_expression", "alphagen_expression"
    ] = Field(default="qrs_expression", description="显式公式语言方言")
    execution_backend: Literal["panel_numpy_f64"] = Field(
        default="panel_numpy_f64", description="float64面板执行后端"
    )

    @model_validator(mode="after")
    def validate_formula(self):
        """注册前拒绝所有非法语法与窗口。"""
        expression_warmup(self.expression, self.factor_language)
        return self


def warmup(parameters: ParameterModel) -> int:
    """推导嵌套表达式的完整历史预热。"""
    return expression_warmup(parameters.expression, parameters.factor_language)


def compute(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """按完整日期网格求值，横截面操作自然消费当日全部合格输入。"""
    parsed = ParameterModel.model_validate(parameters.model_dump())
    fields = expression_fields(parsed.expression, parsed.factor_language)
    dates = sorted(
        {pd.Timestamp(day).date() for frame in frames.values() for day in frame.date}
    )
    panels = {}
    for field in fields:
        if any(field not in frame for frame in frames.values()):
            raise ValueError(f"表达式输入缺少字段: {field}")
        panels[field] = pd.DataFrame(
            {
                symbol: pd.Series(
                    frame[field].to_numpy(), index=pd.to_datetime(frame.date).dt.date
                ).reindex(dates)
                for symbol, frame in frames.items()
            },
            index=dates,
        )
    computed = evaluate_expression(parsed.expression, panels, parsed.factor_language)
    return build_factor_frame(
        FACTOR_ID,
        {
            instrument_id_for_frame(frame, symbol): pd.DataFrame(
                {"date": dates, "value": computed[symbol].to_numpy()}
            )
            for symbol, frame in frames.items()
        },
        context,
    )
