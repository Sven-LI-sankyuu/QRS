"""核验离线体检速度、索引异常呈现和密钥脱敏。"""

import json

from _data_infra_fixtures import demo_settings as demo_settings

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
