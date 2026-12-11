"""记录因子评价值、单位、样本分母与无定义原因。"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from qrs.contracts import StrictModel


class ResearchMetric(StrictModel):
    """保存具名统计结果及其单位、有效样本分母和无定义原因。"""

    output_key: str
    stage: Literal["raw", "processed", "combined"]
    label_key: str | None
    segment: Literal["all", "training", "validation", "final_observation"]
    method: str
    metric: str
    value: float | None = Field(allow_inf_nan=False)
    unit: str
    status: Literal["defined", "undefined"]
    reason: str | None = None
    sample_count: int = Field(ge=0)
    sample_total: int = Field(ge=0)
    sample_unit: Literal["periods", "asset_time_cells", "events"]
    statistics_scope: str = "完整冻结样本"

    @model_validator(mode="after")
    def validate_definition(self) -> ResearchMetric:
        """数值与状态保持一致，无定义必须保存具体原因。"""
        if self.sample_count > self.sample_total:
            raise ValueError("有效样本数不能超过分母")
        if self.status == "defined" and (self.value is None or self.reason is not None):
            raise ValueError("有定义指标必须有数值且无失败原因")
        if self.status == "undefined" and (self.value is not None or not self.reason):
            raise ValueError("无定义指标必须为 null 并附原因")
        return self
