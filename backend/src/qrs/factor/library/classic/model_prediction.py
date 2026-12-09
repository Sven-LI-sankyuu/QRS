"""冻结模型预测作为派生 Factor；输入保留模型摘要和真实可用时刻。"""

import pandas as pd
from pydantic import BaseModel, ConfigDict

from qrs.factor.definition.base import (
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)

FACTOR_ID = "model_prediction"


class ParameterModel(BaseModel):
    """模型身份逐行保存在输入血缘，公式无额外参数。"""

    model_config = ConfigDict(extra="forbid")


def warmup(parameters):
    """冻结模型推断无需额外历史预热。"""
    return 0


def compute(frames, parameters, context):
    """预测值不重算训练，只校验模型可用时间与来源摘要。"""
    values = {}
    for symbol, frame in frames.items():
        normalized = validate_input_frame(
            frame,
            symbol,
            [
                "date",
                "model_score",
                "model_available_at",
                "model_artifact_sha256",
                "available_at",
            ],
        )
        models = pd.to_datetime(normalized.model_available_at, utc=True, errors="raise")
        available = pd.to_datetime(normalized.available_at, utc=True, errors="raise")
        if (
            models.isna().any()
            or available.isna().any()
            or (models > available).any()
            or not normalized.model_artifact_sha256.str.fullmatch(r"[0-9a-f]{64}").all()
        ):
            raise ValueError("预测来源摘要或模型可用时间无效")
        values[instrument_id_for_frame(frame, symbol)] = normalized[
            ["date", "model_score"]
        ].rename(columns={"model_score": "value"})
    return build_factor_frame(FACTOR_ID, values, context)
