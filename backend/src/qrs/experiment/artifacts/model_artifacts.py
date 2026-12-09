"""模型工件在 Run 与 Release 间的只读引用及按真实可用时刻原子切换。"""

import hashlib
import json
from pathlib import Path

import pandas as pd
from pydantic import Field

from qrs.brokers.contracts import BrokerModel
from qrs.experiment.research.forecasting import LinearForecaster
from qrs.io import write_private_bytes


class ModelArtifactRef(BrokerModel):
    """模型属于既有 Run，通过内容摘要引用，不创建独立领域身份。"""

    run_id: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def artifact_path(run_directory, digest):
    """校验文件内容后返回精确工件路径。"""
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("模型摘要格式无效")
    path = Path(run_directory) / "model_artifacts" / f"{digest}.json"
    if not path.exists():
        path = Path(run_directory) / "external-bundle" / "raw" / f"model-{digest}.json"
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError("模型文件摘要不同")
    return path


class ModelArtifactSchedule:
    """单部署模型指针；迟到模型从实际可用时间起生效，原指针切换原子完成。"""

    def __init__(self, directory):
        """仅保存引用，拟合参数始终留在不可变 Run 工件内。"""
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.pointer = self.directory / "active-model.json"

    def activate(self, reference, run_directory, *, scheduled_at, now):
        """核验计划时刻、真实训练完成时刻和摘要后原子发布。"""
        path = artifact_path(run_directory, reference.sha256)
        body = json.loads(path.read_text())
        available, scheduled, moment = map(
            pd.Timestamp, (body["model_available_at"], scheduled_at, now)
        )
        if any(
            t.tzinfo is None for t in (available, scheduled, moment)
        ) or moment < max(available, scheduled):
            raise ValueError("模型尚不能激活")
        record = dict(
            reference=reference.model_dump(mode="json"),
            scheduled_at=scheduled.isoformat(),
            effective_at=moment.isoformat(),
            model_available_at=available.isoformat(),
        )
        from qrs.storage.event_journal import _exclusive_publish
        from qrs.storage.locking import exclusive_lock

        with exclusive_lock(self.directory / "model.lock", wait=True):
            if self.pointer.exists():
                previous = json.loads(self.pointer.read_text())
                if moment < pd.Timestamp(previous["effective_at"]):
                    raise ValueError("模型生效时间不能倒退")
            name = moment.strftime("%Y%m%dT%H%M%S%f") + "-" + reference.sha256 + ".json"
            history = self.directory / name
            if history.exists() and json.loads(history.read_text()) != record:
                raise ValueError("模型切换身份冲突")
            if not history.exists():
                _exclusive_publish(history, record)
            write_private_bytes(
                self.pointer, json.dumps(record, sort_keys=True).encode()
            )
        return record

    def load(self, run_directory, *, decision_at):
        """依据实际激活记录加载冻结模型，拒绝回填到更早的决策。"""
        record = json.loads(self.pointer.read_text())
        if pd.Timestamp(decision_at) < pd.Timestamp(record["effective_at"]):
            raise ValueError("模型未在此决策时刻激活")
        ref = record["reference"]
        return LinearForecaster.load(
            artifact_path(run_directory, ref["sha256"]), expected_digest=ref["sha256"]
        )
