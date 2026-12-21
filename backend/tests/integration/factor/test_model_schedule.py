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


def test_per_timestamp_forecast(tmp_path, monkeypatch):
    """同一决策时点只做一次批量推断。保留迟到行、并列样本与落盘顺序。"""
    from datetime import timedelta

    from qrs.experiment.research.forecasting import rolling_forecast

    times = pd.date_range("2025-01-01", periods=16, tz="UTC").repeat(3)
    data = pd.DataFrame(
        dict(
            observation_at=times,
            instrument_id=list("CAB") * 16,
            label_start=times,
            label_end=times + timedelta(hours=4),
            label_available_at=times + timedelta(hours=5),
            feature_available_at=times,
        ),
        index=np.arange(len(times)) + 100,
    )
    x = pd.DataFrame({"x": np.repeat(np.arange(16), 3)}, index=data.index)
    predict = RidgeForecaster.predict
    calls = []

    def record(self, features, *, decision_at):
        """区分选参和测试推断，确认测试窗口不跨时点。"""
        if decision_at >= times[30]:
            assert data.loc[features.index].observation_at.eq(decision_at).all()
            calls.append((decision_at, len(features)))
        return predict(self, features, decision_at=decision_at)

    monkeypatch.setattr(RidgeForecaster, "predict", record)
    result = rolling_forecast(
        x,
        data,
        x.x.to_numpy(),
        run_directory=tmp_path,
        input_version="feed@1",
        label_contract={"end": "actual"},
        train_sessions=6,
        validation_sessions=4,
        test_sessions=6,
        fit_duration=timedelta(seconds=1),
    )
    assert calls == [(stamp, 3) for stamp in times[33::3]]
    values = result.factors
    assert values.status.eq("not_yet_available").sum() == 3
    assert values.groupby("decision_at").value.nunique().max() == 1
    assert values.instrument_id.tolist() == list("ABC") * 6
    pd.testing.assert_frame_equal(
        values.reset_index(drop=True),
        pd.read_parquet(tmp_path / "factor_predictions.parquet"),
        check_exact=True,
    )
