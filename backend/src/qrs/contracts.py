"""跨领域严格模型、JSON 值、运行用途与参数说明校验。"""

from __future__ import annotations

from enum import StrEnum
from typing import TypeAliasType, get_args

from pydantic import BaseModel, ConfigDict


class StrictModel(BaseModel):
    """拒绝未知字段的公共模型基类。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


type JsonScalar = int | float | str | bool | None


type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]


def validate_parameter_descriptions(parameter_model: type[BaseModel]) -> None:
    """检查策略和因子参数的正式说明，包含它们拥有的嵌套配置。

    引用数据集等其他领域的模型由对应领域维护。这里只检查描述是否非空，
    研究作者仍须核对说明是否自包含、与实际规则及单位一致。
    """
    checked: set[type[BaseModel]] = set()
    aliases: set[TypeAliasType] = set()
    missing: list[str] = []

    def inspect_annotation(annotation: object) -> None:
        """展开类型别名、联合和容器中的领域配置。"""
        if isinstance(annotation, TypeAliasType):
            if annotation not in aliases:
                aliases.add(annotation)
                inspect_annotation(annotation.__value__)
        elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
            if (
                annotation.__module__.startswith(("qrs.strategy.", "qrs.factor."))
                or annotation.__module__ == parameter_model.__module__
            ):
                inspect_model(annotation)
        else:
            for argument in get_args(annotation):
                inspect_annotation(argument)

    def inspect_model(model: type[BaseModel]) -> None:
        """收集缺少说明的字段路径，并避免递归模型重复检查。"""
        if model in checked:
            return
        checked.add(model)
        for name, field in model.model_fields.items():
            if not field.description or not field.description.strip():
                missing.append(f"{model.__name__}.{name}")
            inspect_annotation(field.annotation)

    inspect_model(parameter_model)
    if missing:
        raise ValueError(f"参数模型缺少非空 Field(description=...) 说明: {missing}")


class RunMode(StrEnum):
    """系统支持的运行模式。"""

    BACKTEST = "backtest"
    RESEARCH = "research"
    PAPER = "paper"
    LIVE = "live"


class QueryModel(BaseModel):
    """为查询响应提供严格且可序列化的公共基类。"""

    model_config = ConfigDict(extra="forbid")
