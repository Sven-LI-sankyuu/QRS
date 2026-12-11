"""显式 dry-run 保持只读，未知历史引用与活动写者均不被扩大删除范围。"""

import json

from typer.testing import CliRunner

from qrs.cli.app import app


def test_dry_run_preserves_legacy_jobs(tmp_path, monkeypatch):
    """零实验引用不足以证明历史任务可删，预览应准确保留未知对象。"""
    storage = tmp_path / "storage"
    job = storage / "data_jobs/old-job"
    job.mkdir(parents=True)
    payload = job / "chunk.parquet"
    payload.write_bytes(b"historical-private-evidence")
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(storage))
    result = CliRunner().invoke(app, ["storage", "prune", "--dry-run"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["orphan_jobs"]["mode"] == "report_only"
    assert report["orphan_jobs"]["candidate_count"] == 0
    assert report["orphan_jobs"]["blocked"][0]["eligible"] is False
    assert payload.read_bytes() == b"historical-private-evidence"
    conflict = CliRunner().invoke(app, ["storage", "prune", "--dry-run", "--apply"])
    assert conflict.exit_code != 0
    assert payload.exists()
