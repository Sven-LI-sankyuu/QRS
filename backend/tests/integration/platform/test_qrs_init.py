"""核验空目录初始化、显式独立配置和合成演示的正式发布。"""

import json

from typer.testing import CliRunner

from qrs.cli.app import app
from qrs.config import default_workspace_path, get_settings
from qrs.deployment.definition.manifest import load_deployment_manifest


def test_default_workspace(tmp_path, monkeypatch):
    """源码默认目录、显式路径和已有账户路径指向相同的实际工作区。"""
    monkeypatch.delenv("QRS_WORKSPACE", raising=False)
    monkeypatch.setenv("QRS_PROJECT_ROOT", str(tmp_path))
    local = tmp_path / "workspaces/local"
    assert default_workspace_path() == local
    original = tmp_path / "original"
    original.mkdir()
    local.parent.mkdir()
    local.symlink_to(original, target_is_directory=True)
    assert default_workspace_path() == original
    monkeypatch.setenv("QRS_WORKSPACE", str(tmp_path / "other"))
    assert default_workspace_path() == tmp_path / "other"


def test_initialize_with_demo(tmp_path, monkeypatch):
    """初始化结果可独立读取，模拟账户默认没有下单许可。"""
    root = tmp_path / "workspace"
    result = CliRunner().invoke(app, ["init", "--dir", str(root), "--with-demo"])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    assert receipt["synthetic"] is True
    assert receipt["demo"]["synthetic"] is True
    assert (root / "configs/network/proxy.yaml.example").is_file()
    assert not (root / ".qrs/control-token").exists()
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
    before = (root / "qrs-workspace.json").read_bytes()
    refused = CliRunner().invoke(app, ["init", "--dir", str(root)])
    assert refused.exit_code != 0
    assert (root / "qrs-workspace.json").read_bytes() == before


def test_workspace_git_boundary(tmp_path, monkeypatch):
    """源码仓只保留官方原件，初始化在独立本地仓记录可还原的用户骨架。"""
    from qrs.workspace_git import git

    monkeypatch.setenv("QRS_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git(tmp_path, "init", "-b", "main")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Fixture")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "fixture@example.invalid")
    root = tmp_path / "workspaces/local"
    result = CliRunner().invoke(app, ["init", "--with-examples"])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    assert receipt["workspace"] == str(root)
    assert git(root, "rev-parse", "--show-toplevel").stdout.strip() == str(root)
    assert git(root, "rev-parse", "HEAD").stdout.strip() == receipt["git"]["commit"]
    assert not git(root, "remote").stdout
    assert not git(root, "status", "--porcelain").stdout
    assert not git(tmp_path, "ls-files").stdout
    files = set(git(root, "ls-files").stdout.splitlines())
    assert {
        "qrs-workspace.json",
        "strategies/channel/strategy.py",
        "factors/momentum.py",
        "deployments/channel_paper/deployment.yaml",
        "extensions/.gitkeep",
        "experiments/.gitkeep",
        ".gitignore",
        ".env.example",
        "uv.lock",
    } <= files
    for path in (".env", "storage/test.csv", ".runtime/session", ".qrs/paths.json"):
        assert git(root, "check-ignore", path).stdout.strip() == path


def test_init_without_git_identity(tmp_path, monkeypatch):
    """没有作者信息时只暂存骨架，不伪造身份或改写全局 Git 设置。"""
    from qrs.workspace_git import git

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{role}_NAME", raising=False)
        monkeypatch.delenv(f"GIT_{role}_EMAIL", raising=False)
    root = tmp_path / "owned"
    result = CliRunner().invoke(app, ["init", "--dir", str(root)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["git"]["commit"] is None
    assert git(root, "rev-parse", "--verify", "HEAD", check=False).returncode
    assert "strategies/.gitkeep" in git(root, "ls-files").stdout.splitlines()


def test_protect_official_examples(tmp_path):
    """使用已安装的命令时也拒绝把用户工作区写入公开源码案例树。"""
    (tmp_path / "release").mkdir()
    (tmp_path / "release/public-manifest.yaml").touch()
    path = tmp_path / "workspaces/examples/research"
    result = CliRunner().invoke(app, ["init", "--dir", str(path)])
    assert result.exit_code != 0
    assert "公开案例" in str(result.exception) + result.output
    assert not path.exists()
