"""将规范包中的冻结预测原件投影成既有Run因子工件，继续复用派生值发布。"""

import io
import json
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from qrs.data.assets.contracts import DatasetRef
from qrs.data.assets.factor_frame import validate_factor_frame
from qrs.factor.definition.registry import get_factor
from qrs.io import sha256_file, write_json


def write_forecast_evidence(bundle, frame, data):
    """输出标准Factor长表和冻结定义，来源必须与事前成本合同中的精确引用一致。"""
    validate_factor_frame(frame)
    if set(frame.factor_id) != {"model_prediction"} or set(frame.stage) != {"raw"}:
        raise ValueError("预测原件必须是已登记 model_prediction 的 raw 输出")
    reference = DatasetRef.model_validate(data).model_dump(mode="json")
    registration = get_factor("model_prediction")
    encoded = json.loads(
        frame.to_json(orient="table", date_format="iso", date_unit="ns", index=False)
    )
    records = frame.astype(object).where(frame.notna(), None).to_dict(orient="records")
    for record in records:
        for key, value in record.items():
            if isinstance(value, (date, datetime)):
                record[key] = value.isoformat()
            elif hasattr(value, "item"):
                record[key] = value.item()
    encoded["data"] = records
    write_json(Path(bundle) / "raw/predictions.json", encoded)
    write_json(
        Path(bundle) / "raw/prediction-definition.json",
        dict(
            factor_data=reference,
            definitions={
                "model_prediction": dict(
                    definition=registration.definition.model_dump(mode="json"),
                    parameters={},
                    processing={},
                    parameter_schema=registration.parameter_model.model_json_schema(),
                )
            },
        ),
    )


def restore_forecast_artifacts(run, bundle, verified):
    """仅从已校验原件生成物理索引工件，绑定数据引用及每行模型摘要。"""
    files = {
        entry["role"]: entry["path"]
        for entry in verified.meta["raw_files"]
        if entry["role"] in {"factor_predictions", "factor_definition"}
    }
    if not files:
        return
    if set(files) != {"factor_predictions", "factor_definition"}:
        raise ValueError("预测值与冻结定义须同时提供")
    data = json.loads((Path(bundle) / files["factor_definition"]).read_text())
    reference = DatasetRef.model_validate(data["factor_data"]).model_dump(mode="json")
    if reference != verified.meta["cost_model"].get("factor_data"):
        raise ValueError("预测来源与事前冻结的数据引用不同")
    frame = pd.read_json(
        io.StringIO((Path(bundle) / files["factor_predictions"]).read_text()),
        orient="table",
        precise_float=True,
    )
    validate_factor_frame(frame)
    if set(frame.factor_id) != {"model_prediction"}:
        raise ValueError("规范预测的因子身份不同")
    available_models = {
        entry["path"].split("model-")[-1].removesuffix(".json")
        for entry in verified.meta["raw_files"]
        if entry["role"] == "model_artifact"
    }
    if not set(frame.model_artifact_sha256) <= available_models:
        raise ValueError("预测记录引用的模型工件不完整")
    for digest in set(frame.model_artifact_sha256):
        model_path = Path(bundle) / "raw" / f"model-{digest}.json"
        if sha256_file(model_path) != digest:
            raise ValueError("预测引用的模型摘要不同")
        available = pd.Timestamp(
            json.loads(model_path.read_text())["model_available_at"]
        )
        valid = frame.loc[
            frame.model_artifact_sha256.eq(digest) & frame.status.eq("valid")
        ]
        if (pd.to_datetime(valid.decision_at, utc=True) < available).any():
            raise ValueError("预测早于模型实际可用时刻")
    frame.to_parquet(Path(run) / "factors.parquet", index=False)
    write_json(Path(run) / "factor_metrics.json", data)
