"""计算已公开总资产相对上一年同期的增长率。

数据层按精确 SEC revision 和决策时刻对齐两个报表时点，公式只读取对齐后的
平台字段，并把来源事实、申报及版本保留到研究工件。
"""

from __future__ import annotations

from typing import Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
)

FACTOR_ID = "sec_asset_growth"


class SecDatasetRef(BaseModel):
    """冻结辅助财务版本、公开延迟和修订选择政策。"""

    model_config = ConfigDict(extra="forbid")
    source_id: Literal["sec"] = Field(
        default="sec", description="财务数据来源，固定为 sec。"
    )
    dataset_id: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$",
        description="已注册财务数据集的稳定标识。",
    )
    revision: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$",
        description="财务数据集的精确不可变修订版本。",
    )
    availability_policy: Literal["accepted_plus_1h"] = Field(
        default="accepted_plus_1h",
        description="公开可用时间政策，固定为受理时间加一小时。",
    )
    version_policy: Literal["latest_known", "first_disclosed"] = Field(
        default="latest_known",
        description=(
            "历史修订选择规则：latest_known 使用当时最新已知"
            "版本，first_disclosed 使用首次披露版本。"
        ),
    )
    survivorship_bias: Literal["current_constituents"] = Field(
        default="current_constituents",
        description=(
            "样本选择偏差声明，当前为依据现有成分选择的 current_constituents。"
        ),
    )


class ParameterModel(BaseModel):
    """要求精确财务引用及最新期间的最大允许年龄。"""

    model_config = ConfigDict(extra="forbid")
    sec_ref: SecDatasetRef = Field(
        description=(
            "美国证券交易委员会（SEC）财务数据的精确版本与历史公开政策"
            "，须填写稳定的数据集和修订标识。"
        )
    )
    max_age_days: int = Field(
        default=180,
        ge=1,
        le=730,
        description=("允许最新财务期间距离决策日期的最长天数，超过时按过期数据处理。"),
    )


def warmup(parameters: ParameterModel) -> int:
    """公式自身无需价格窗口，财务历史完整性由数据层检查。"""
    return 0


def compute(
    frames: dict[str, pd.DataFrame], parameters: BaseModel, context: FactorContext
) -> pd.DataFrame:
    """读取已对齐的同比数字并保留两份原始事实和财务可用时刻。"""
    parts = []
    for symbol, frame in frames.items():
        required = {
            "sec_asset_growth",
            "sec_available_at",
            "sec_raw_fact_ids",
            "sec_accessions",
            "sec_revision",
        }
        if not required <= set(frame):
            raise ValueError("资产增长因子必须经数据层完成 SEC 历史时点对齐")
        result = build_factor_frame(
            FACTOR_ID,
            {
                instrument_id_for_frame(frame, symbol): pd.DataFrame(
                    {"date": frame["date"], "value": frame["sec_asset_growth"]}
                )
            },
            context,
        )
        for key in sorted(required - {"sec_asset_growth"}):
            result[key] = frame[key].to_numpy()
        result.loc[result["value"].isna(), "status"] = "input_missing"
        parts.append(result)
    return pd.concat(parts, ignore_index=True)
