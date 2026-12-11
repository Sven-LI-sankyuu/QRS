"""冻结模型指针的迟到切换与历史时间拒绝。"""

import numpy as np
import pandas as pd
import pytest

from qrs.experiment.artifacts.model_artifacts import (
    ModelArtifactRef,
    ModelArtifactSchedule,
)
from qrs.experiment.research.forecasting import RidgeForecaster


def test_atomic_schedule(tmp_path):
    """模型实际晚两天完成时不能回填，第二次发布可原子替换第一份。"""
    features = pd.DataFrame({"x": np.arange(10, dtype=float)})
    model = RidgeForecaster().fit(
        features,
        features.x,
        input_version="frozen@1",
        label_contract={"end": "actual"},
        trained_until="2024-01-01T00:00Z",
        model_available_at="2024-01-04T00:00Z",
    )
    digest = model.freeze(tmp_path)
    reference = ModelArtifactRef(run_id="run-test", sha256=digest)
    schedule = ModelArtifactSchedule(tmp_path / "schedule")
    with pytest.raises(ValueError, match="尚不能激活"):
        schedule.activate(
            reference,
            tmp_path,
            scheduled_at="2024-01-02T00:00Z",
            now="2024-01-03T00:00Z",
        )
    record = schedule.activate(
        reference, tmp_path, scheduled_at="2024-01-02T00:00Z", now="2024-01-04T00:00Z"
    )
    assert record["effective_at"].startswith("2024-01-04")
    with pytest.raises(ValueError, match="未在此"):
        schedule.load(tmp_path, decision_at="2024-01-03T00:00Z")
    schedule.activate(
        reference, tmp_path, scheduled_at="2024-01-05T00:00Z", now="2024-01-05T00:00Z"
    )
    loaded = schedule.load(tmp_path, decision_at="2024-01-06T00:00Z")
    np.testing.assert_allclose(
        loaded.predict(features, decision_at="2024-01-06T00:00Z"),
        model.predict(features, decision_at="2024-01-06T00:00Z"),
    )
