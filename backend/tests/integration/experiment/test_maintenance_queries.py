"""核验当前查询与归档之间的隔离。"""

import sqlite3

import pytest
from fastapi.testclient import TestClient
from support.paths import BACKEND_ROOT

from qrs.api.app import create_app
from qrs.config import Settings
from qrs.io import write_json


@pytest.mark.parametrize("configured", [False, True])
def test_queries_ignore_archived_maintenance(tmp_path, configured):
    """旧文件存在且当前账本缺失时，查询保留未知状态且不会执行转换。"""
    root = BACKEND_ROOT
    settings = Settings(root, tmp_path, workspace_root=tmp_path)
    if configured:
        write_json(
            settings.config_root / "data/benchmark-library/cn-market-watch-1d.yaml",
            {
                "schema_version": "1.0",
                "dataset_id": "cn-market-watch-1d",
                "price_field": "adjclose",
                "benchmarks": [
                    {
                        "benchmark_id": "sample",
                        "name": "样本",
                        "upstream_symbol": "TEST",
                        "instrument_name": "样本指数",
                        "relationship": "index",
                        "asset_class": "equity",
                        "market": "cn_equity",
                        "calendar": "XSHG",
                        "currency": "CNY",
                        "timezone": "Asia/Shanghai",
                    }
                ],
            },
        )
    settings.ensure_directories()
    directory = tmp_path / "market_watch"
    status = directory / "service-status.json"
    old_session = directory / "cn_equity/2026-12-09/latest.json"
    write_json(status, {"state": "healthy", "target_session": "2026-12-09"})
    write_json(old_session, {"file": "archive"})
    original = [path.read_bytes() for path in (status, old_session)]
    client = TestClient(create_app(settings))
    for path in (
        "data-jobs",
        "data-maintenance",
        "market-watch/sessions",
        "data-pipelines",
        "overview",
    ):
        response = client.get("/api/" + path)
        assert response.status_code == 200, response.text
        value = response.json()
        if path == "market-watch/sessions":
            assert value["sessions"] == [] and value["service"] is None
            if configured:
                assert value["pipeline"]["freshness"] == "missing"
                assert value["target_session"] and value["lagging"]
            else:
                assert value["pipeline"] is None and value["target_session"] is None
                assert not value["lagging"]
        elif path == "data-maintenance":
            assert all(
                row["service"] is None and not row["target_published"] for row in value
            )
        elif path == "data-jobs":
            assert all(
                row["phase"] == "waiting" and row["kind"] == "maintenance"
                for row in value
            )
    assert not (tmp_path / "data_ops.db").exists()
    with sqlite3.connect(settings.registry_path) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name='data_job_index_metadata'"
        ).fetchall()
    assert [path.read_bytes() for path in (status, old_session)] == original


def test_experiment_admission_and_release(tmp_path, monkeypatch):
    """同一目录跨进程互斥。资源不足、业务异常都释放锁且不影响部署。"""
    import os
    import subprocess
    import sys

    import pytest

    from qrs.config import Settings
    from qrs.experiment.runs import service

    settings = Settings(tmp_path, tmp_path / "sample")
    monkeypatch.setattr(service, "_memory_headroom", lambda: 1024 << 20)
    monkeypatch.setenv("QRS_RESEARCH_MIN_FREE_MIB", "2048")
    with pytest.raises(MemoryError, match="2048"):
        with service._research_slot(settings):
            pytest.fail("内存不足时不得进入计算")
    monkeypatch.setenv("QRS_RESEARCH_MIN_FREE_MIB", "256")
    child = """
from pathlib import Path
import sys
from qrs.config import Settings
from qrs.experiment.runs.service import _research_slot
with _research_slot(Settings(Path(sys.argv[1]), Path(sys.argv[2]))):
    pass
"""
    with pytest.raises(ValueError, match="中断"):
        with service._research_slot(settings):
            outcome = subprocess.run(
                [sys.executable, "-c", child, tmp_path, settings.storage_root],
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            )
            assert outcome.returncode != 0
            assert "已有研究运行" in outcome.stderr
            raise ValueError("中断")
    with service._research_slot(settings):
        assert settings.registry_path.parent.is_dir()
