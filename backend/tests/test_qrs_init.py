"""核验空目录初始化、显式独立配置和合成演示的正式发布。"""

import json
import stat

from typer.testing import CliRunner

from qrs.cli.app import app
from qrs.config import get_settings
from qrs.deployment.definition.manifest import load_deployment_manifest


def test_initialize_with_demo(tmp_path, monkeypatch):
    """初始化结果可独立读取，模拟账户默认没有下单许可。"""
    root = tmp_path / "workspace"
    result = CliRunner().invoke(app, ["init", "--dir", str(root), "--with-demo"])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    assert receipt["synthetic"] is True
    assert receipt["demo"]["synthetic"] is True
    assert (root / "configs/network/proxy.yaml.example").is_file()
    assert stat.S_IMODE((root / ".qrs/control-token").stat().st_mode) == 0o600
    manifest = load_deployment_manifest(root / "deployments/demo-paper/deployment.yaml")
    assert manifest.broker.kind == "paper_sim"
    assert manifest.execution_policy.allow_order_submission is False
    monkeypatch.delenv("QRS_STORAGE_ROOT", raising=False)
    monkeypatch.setenv("QRS_WORKSPACE", str(root))
    settings = get_settings()
    assert settings.storage_root == root / "storage"
    assert settings.config_root == root / "configs"
    assert settings.env_path == root / ".env"
    assert settings.backend_root != root
    from fastapi.testclient import TestClient

    from qrs.api.app import create_app

    with TestClient(create_app(settings)) as client:
        feeds = client.get("/api/data-feeds")
        assert feeds.status_code == 200, feeds.text
        assert feeds.json()
        pipelines = client.get("/api/data-pipelines")
        assert pipelines.status_code == 200, pipelines.text
        assert pipelines.json()["pipelines"] == []
    before = (root / ".qrs/control-token").read_bytes()
    refused = CliRunner().invoke(app, ["init", "--dir", str(root)])
    assert refused.exit_code != 0
    assert (root / ".qrs/control-token").read_bytes() == before
