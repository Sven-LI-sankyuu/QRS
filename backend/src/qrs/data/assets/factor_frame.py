"""定义因子值网格的存储字段、空值原因与时点校验。"""

from enum import StrEnum

import numpy as np
import pandas as pd

FACTOR_SCHEMA_VERSION = "2.0"
FACTOR_COLUMNS = [
    "schema_version",
    "date",
    "observed_at",
    "available_at",
    "decision_at",
    "instrument_id",
    "factor_id",
    "factor_key",
    "output_key",
    "stage",
    "value",
    "status",
]


class FactorStatus(StrEnum):
    """区分有效值和各种合法无值原因。"""

    VALID = "valid"
    WARMUP = "warmup"
    INPUT_MISSING = "input_missing"
    MATHEMATICALLY_UNDEFINED = "mathematically_undefined"
    NOT_YET_AVAILABLE = "not_yet_available"
    LABEL_UNAVAILABLE = "label_unavailable"
    STALE = "stale"
    NOT_APPLICABLE = "not_applicable"
    CONFIRMED_NO_EVENT = "confirmed_no_event"
    EVENT_INTENSITY_UNDEFINED = "event_intensity_undefined"


def validate_factor_frame(values: pd.DataFrame) -> None:
    """验证分版本因子记录的身份、数值与时间约束。"""
    missing = sorted(set(FACTOR_COLUMNS) - set(values.columns))
    if missing:
        raise ValueError(f"Factor 记录缺少字段: {missing}")
    key = ["output_key", "stage", "decision_at", "instrument_id"]
    if values.duplicated(key).any():
        raise ValueError(f"Factor 输出存在重复键: {key}")
    numeric = pd.to_numeric(values["value"], errors="raise")
    valid_numeric = numeric.dropna().to_numpy(dtype=float)
    if not np.isfinite(valid_numeric).all():
        raise ValueError("Factor 输出包含非有限数值")
    available = pd.to_datetime(
        values["available_at"], utc=True, errors="raise", cache=False
    )
    observed = pd.to_datetime(
        values["observed_at"], utc=True, errors="raise", cache=False
    )
    decision = pd.to_datetime(
        values["decision_at"], utc=True, errors="raise", cache=False
    )
    if (available < observed).any():
        raise ValueError("Factor available_at 不能早于 observed_at")
    valid_statuses = {item.value for item in FactorStatus}
    unknown = sorted(set(values["status"].astype(str)) - valid_statuses)
    if unknown:
        raise ValueError(f"Factor status 不受支持: {unknown}")
    visible = values["status"].astype(str) == FactorStatus.VALID.value
    derived = values["stage"].astype(str).isin({"processed", "combined"})
    if (available.loc[visible & derived] > decision.loc[visible & derived]).any():
        raise ValueError("派生 Factor 值在决策时刻尚不可得")
    if numeric.loc[visible].isna().any():
        raise ValueError("有效 Factor 记录不能缺少数值")
    invalid_with_values = numeric.loc[~visible].notna()
    allowed_no_event = (
        values.loc[~visible, "status"].astype(str)
        == FactorStatus.CONFIRMED_NO_EVENT.value
    )
    if (invalid_with_values & ~allowed_no_event).any():
        raise ValueError("无效状态不能携带数值")
