"""核验离线体检速度、索引异常呈现和密钥脱敏。"""

import json

from qrs.config import Settings
from qrs.data.pipelines.doctor import data_doctor


def test_empty_workspace_is_readonly_and_secret_status_is_redacted(
    tmp_path, monkeypatch
):
    """未初始化存储可体检且不写数据库，凭据只暴露配置状态。"""
    settings = Settings(tmp_path, tmp_path / "absent")
    monkeypatch.setenv("MASSIVE_API_KEY", "very-secret-never-output")
    report = data_doctor(settings)
    assert report["credentials"]["MASSIVE_API_KEY"] == "configured"
    assert "very-secret" not in json.dumps(report)
    assert not settings.storage_root.exists() and report["elapsed_s"] < 2


def test_published_feeds_and_missing_manifest_are_reported(demo_settings, tmp_path):
    """正式样本四源可读，索引指向不存在文件会明确报告故障。"""
    from unittest.mock import patch

    settings, _ = demo_settings
    report = data_doctor(settings)
    assert len(report["feeds"]) == 4 and all(
        item["status"] == "published" for item in report["feeds"]
    )
    assert report["elapsed_s"] < 2 and report["dependency_graph"]["status"] == "passed"
    original = __import__("pathlib").Path.is_file

    def missing(path):
        """仅模拟清单丢失，其他文件事实保持真实。"""
        return False if path.name == "manifest.json" else original(path)

    with patch("pathlib.Path.is_file", missing):
        bad = data_doctor(settings)
    assert any(issue["code"] == "INDEX_STORAGE_MISMATCH" for issue in bad["issues"])


def test_indexed_coverage_detects_internal_gap(tmp_path, monkeypatch):
    """最末日已发布仍保留中间缺口，缺同版凭证时不能把水位当成逐日核验。"""
    from datetime import UTC, datetime

    from qrs.data.query.market_watch import indexed_sessions
    from qrs.storage import sqlite_index

    workspace = Settings(tmp_path, tmp_path / "storage", tmp_path)
    pipeline = dict(pipeline_id="cn", source_id="sample", dataset_key="watch:sample")
    dates = ["2026-12-16", "2026-12-18"]
    now = datetime(2026, 12, 20, tzinfo=UTC)

    def evidence(path, sql, args):
        """核对离线读取所限定的身份。"""
        assert args[:3] == ("cn", "sample", "watch:sample")
        return [{"dates": json.dumps(dates)}] if args[3] == "current" else []

    monkeypatch.setattr(sqlite_index, "readonly_rows", evidence)
    args = workspace, pipeline, dict(revision="current"), {}, now
    result = indexed_sessions(*args)
    assert result["missing_dates"] == ["2026-12-17"] and result["lagging"]
    dates.append("2026-12-17")
    assert not indexed_sessions(*args)["lagging"]
    other = indexed_sessions(workspace, pipeline, dict(revision="other"), {}, now)
    assert other["coverage"] == "unverified" and not other["covered_dates"]
