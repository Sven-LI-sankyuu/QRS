"""冻结模型字节摘要、特征重排、缺列和新进程重载。"""

import hashlib
import json
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

from qrs.experiment.research.forecasting import (
    LassoForecaster,
    LightGBMForecaster,
    RidgeForecaster,
)


@pytest.mark.parametrize("kind", [RidgeForecaster, LassoForecaster, LightGBMForecaster])
def test_frozen_model(tmp_path, kind):
    """各模型真正拟合、保存和跨进程预测，不用替代模型。"""
    if kind is LightGBMForecaster:
        try:
            import lightgbm  # noqa: F401
        except ImportError:
            with pytest.raises(ImportError, match="qrs-sven\\[ml\\]"):
                kind()
            return
    frame = pd.DataFrame({"a": np.arange(80, dtype=float), "b": np.sin(np.arange(80))})
    model = kind(alpha=0.01).fit(
        frame,
        frame.a * 0.1 + frame.b,
        input_version="feed@1",
        label_contract={"label_end": "actual"},
        trained_until="2024-01-01T00:00Z",
        model_available_at="2024-01-02T00:00Z",
    )
    digest = model.freeze(tmp_path)
    path = tmp_path / "model_artifacts" / f"{digest}.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert model.freeze(tmp_path) == digest
    loaded = kind.load(path, expected_digest=digest)
    expected = model.predict(frame, decision_at="2024-01-03T00:00Z")
    np.testing.assert_allclose(
        loaded.predict(frame[["b", "a"]], decision_at="2024-01-03T00:00Z"), expected
    )
    with pytest.raises(ValueError, match="feature_columns"):
        loaded.predict(frame[["a"]], decision_at="2024-01-03T00:00Z")
    frame.to_json(tmp_path / "features.json")
    script = """import sys,json,pandas as pd
from pathlib import Path
from qrs.experiment.research.forecasting import RidgeForecaster
model = RidgeForecaster.load(Path(sys.argv[1]), expected_digest=sys.argv[2])
prediction = model.predict(
    pd.read_json(sys.argv[3]), decision_at="2024-01-03T00:00Z"
)
print(json.dumps(prediction.tolist()))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(path),
            digest,
            str(tmp_path / "features.json"),
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    np.testing.assert_allclose(json.loads(result.stdout), expected)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="摘要"):
        kind.load(path, expected_digest=digest)
