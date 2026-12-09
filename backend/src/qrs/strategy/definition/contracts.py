"""声明策略身份、功能分类和可运行条件。"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator, model_validator

from qrs.contracts import JsonValue, RunMode, StrictModel


class StrategyFunctionalKind(StrEnum):
    """描述 Strategy 在系统中承担的主要功能。"""

    INDEPENDENT = "independent"
    COMPOSITE = "composite"


class StrategyBusinessFamily(StrEnum):
    """描述 Strategy 的主要业务逻辑标签。"""

    TREND = "trend"
    REVERSION = "reversion"
    RELATIVE_VALUE = "relative_value"
    CARRY = "carry"
    PREMIA = "premia"
    EVENT = "event"
    VOLATILITY = "volatility"
    MICROSTRUCTURE = "microstructure"
    BENCHMARK = "benchmark"
    OTHER = "other"


class StrategyCompatibility(StrictModel):
    """描述策略可以在哪些市场与运行模式工作。"""

    markets: list[str] = Field(min_length=1)
    asset_types: list[str] = Field(min_length=1)
    frequencies: list[str] = Field(min_length=1)
    modes: list[RunMode] = Field(
        description="正式开放的运行模式；空列表表示仅有决策核心，禁止注册任何运行模式"
    )

    @field_validator("markets", "asset_types", "frequencies")
    @classmethod
    def validate_labels(cls, values: list[str]) -> list[str]:
        """兼容范围中的每项标签必须完整且没有空白字符。"""
        if any(not value or any(char.isspace() for char in value) for value in values):
            raise ValueError("兼容标签不能为空或包含空白字符")
        return values


class StrategyDefinition(StrictModel):
    """描述一个可注册策略及其参数 Schema。"""

    strategy_id: str = Field(min_length=1, pattern=r"^\S+$")
    name: str = Field(min_length=1, pattern=r"\S")
    description: str = Field(
        min_length=1,
        pattern=r"\S",
        description=("新策略说明核心思想、机制或材料依据、信号与配置规则及失效条件。"),
    )
    strategy_functional_kind: StrategyFunctionalKind
    strategy_business_family: StrategyBusinessFamily | None = None
    compatibility: StrategyCompatibility
    data_requirements: list[str] = Field(min_length=1)
    default_parameters: dict[str, JsonValue]
    backtest_engines: tuple[Literal["vnpy", "mt5", "qrs_parity"], ...] = Field(
        default=("vnpy",), min_length=1, description="已有实际实现的回测适配器。"
    )

    @field_validator("data_requirements")
    @classmethod
    def validate_requirements(cls, values: list[str]) -> list[str]:
        """每项数据需求都必须填写，并允许使用完整的自然语言说明。"""
        if any(not value.strip() for value in values):
            raise ValueError("data_requirements 中的每项需求都必须填写")
        return values

    @model_validator(mode="after")
    def validate_classification(self) -> StrategyDefinition:
        """保证功能类型和业务标签的组合具有一致语义。"""
        if (
            self.strategy_functional_kind is StrategyFunctionalKind.INDEPENDENT
            and self.strategy_business_family is None
        ):
            raise ValueError("独立决策策略必须声明 strategy_business_family")
        if len(set(self.backtest_engines)) != len(self.backtest_engines):
            raise ValueError("回测引擎不能重复")
        return self
