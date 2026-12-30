"""在隔离账户核验网页控制的入口认证、账户范围和公开只读合同。"""

import hashlib
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from qrs.api.app import create_app
from qrs.api.public_view import mask_workspace
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment, Deployments


def test_portable_path_mask():
    """隐藏任意卷下的本地文件，同时保留公共链接、登录和复盘路由。"""
    paths = [
        "/".join(("", volume, "research", "private.csv"))
        for volume in ("home", "Users", "compute23", "data-drive", "mnt")
    ] + [r"C:\research\private.csv", "file:///disk/secret.csv"]
    urls = [
        "/login",
        "/experiments/demo",
        "/api/runtime-config",
        "https://example.org/a/b",
        "2026/12/30",
    ]
    assert mask_workspace(urls) == urls
    assert mask_workspace("https://sample:private@example.org/a") == "•••"
    for path in paths:
        assert mask_workspace({"detail": f"读入 {path} 失败"}) == {
            "detail": "读入 ••• 失败"
        }


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """使用全新存储和无私有配置的后端根目录。"""
    monkeypatch.delenv("QRS_ACCESS_MODE", raising=False)
    monkeypatch.delenv("QRS_PUBLIC_SCOPE", raising=False)
    monkeypatch.delenv("QRS_PUBLIC_WORKSPACE", raising=False)
    monkeypatch.setenv("QRS_CONTROL_TOKEN", "t" * 64)
    settings = Settings(tmp_path / "backend", tmp_path / "storage")
    settings.ensure_directories()
    digest = hashlib.sha256(b"synthetic-account").hexdigest()[:20]
    for identity in ("first", "second"):
        Deployments(settings).create(
            Deployment(
                deployment_id=identity,
                name=identity,
                environment="paper",
                account_digest=digest,
                currency="USD",
                started_at=datetime.now(UTC),
                baseline_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
        )
        if identity == "first":
            Deployments(settings).transition("first", "ended", "隔离账户交接")
    return settings, digest


def test_only_cli_changes_shared_account(workspace, monkeypatch):
    """旧入口无论凭据都没有写能力，命令行仍保存账户范围、操作者和恢复记录。"""
    import getpass

    from typer.testing import CliRunner

    from qrs.cli.app import app

    settings, digest = workspace
    monkeypatch.setattr("qrs.cli.deployments.get_settings", lambda: settings)
    runner = CliRunner()
    with TestClient(create_app(settings)) as client:
        for action in ("halt", "resume"):
            path = f"/api/deployments/first/{action}"
            assert path not in client.app.openapi()["paths"]
            for headers in ({}, {"x-qrs-control-token": "t" * 64}):
                assert client.post(
                    path, json={"reason": "test"}, headers=headers
                ).status_code in {404, 405}
        assert client.get("/api/deployments/first/control").json()["history"] == []
        assert (
            runner.invoke(
                app, ["deployment", "halt", "first", "--reason", "隔离停单"]
            ).exit_code
            == 0
        )
        shared = client.get("/api/deployments/second/control").json()
        assert shared["account_digest"] == digest
        assert len(shared["affected_deployments"]) == 2
        assert shared["kill_switch"]["state"] == "halted"
        assert (
            runner.invoke(app, ["deployment", "resume", "first", "--confirm"]).exit_code
            == 0
        )
        history = client.get("/api/deployments/second/control").json()["history"]
        assert [row["state"] for row in history] == ["armed", "halted"]
        assert all(row["operator"] == getpass.getuser() for row in history)
        status = client.get("/api/deployments/first/status").json()
        assert status["lifecycle"] == "ended"
        assert status["execution_gate"]["state"] == "disarmed"
        assert not status["health"]["active_issues"]


@pytest.mark.parametrize("fixed_mode", [False, True])
def test_all_business_writes_forbidden(workspace, monkeypatch, fixed_mode):
    """固定公开服务与公开代理头均返回 403，伪造工作区头不能突破固定模式。"""
    settings, digest = workspace
    if fixed_mode:
        monkeypatch.setenv("QRS_ACCESS_MODE", "public_readonly")
    headers = {
        "x-quant-reader": "workspace" if fixed_mode else "public",
        "x-qrs-control-token": "t" * 64,
    }
    with TestClient(create_app(settings)) as client:
        for route, body in (
            ("/api/preferences", {"market_color_convention": "red_up"}),
            ("/api/deployments/first/halt", {"reason": "test"}),
            (
                "/api/deployments/first/resume",
                {"confirm": True, "account_digest": digest},
            ),
            ("/api/runs/missing/rehydrate", {}),
        ):
            response = client.post(route, json=body, headers=headers)
            assert response.status_code == 403, (route, response.text)
        config = client.get("/api/runtime-config", headers=headers).json()
        assert config["access_mode"] == "public_readonly"
        assert "allow_controls" not in config


def test_authenticated_workspace_scope(workspace, monkeypatch, tmp_path):
    """公网默认看不到私有记录，显式启用后共用工作区查询，权限和缓存仍隔离。"""
    settings, digest = workspace
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    headers = {"x-quant-reader": "public", "x-qrs-public-scope": "workspace"}
    path = "/api/deployments/second/status"
    with TestClient(create_app(settings)) as client:
        assert client.get(path, headers=headers).status_code == 404
    monkeypatch.setenv("QRS_PUBLIC_SCOPE", "workspace")
    with TestClient(create_app(settings)) as client:
        config = client.get("/api/runtime-config", headers=headers).json()
        assert config["login_required"] and not config["allow_writes"]
        assert client.get("/api/runtime-config").json()["allow_writes"]
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert response.json() == client.get(path).json()
        assert response.json()["deployment_id"] == "second"
        assert response.headers["cache-control"] == "private, no-store"
        control = client.get("/api/deployments/second/control", headers=headers)
        assert digest not in control.text
        assert control.json()["account_digest"] == ""
        assert config["allow_review"]
        assert client.get("/api/ops/status", headers=headers).status_code == 403
        assert client.get("/api/overview", headers=headers).json()["alerts"] == []
        assert client.get("/api/runs/demo/logs", headers=headers).status_code == 403
        assert (
            client.get(
                "/api/experiments/missing/market-review", headers=headers
            ).status_code
            != 403
        )
        for route in (
            "/api/preferences",
            "/api/runs/missing/rehydrate",
            "/api/unknown",
        ):
            assert client.post(route, headers=headers, json={}).status_code == 403


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("QRS_PUBLIC_SCOPE", "all"),
        ("QRS_ACCESS_MODE", "public_readonly"),
        ("QRS_PUBLIC_WORKSPACE", "/example"),
    ],
)
def test_conflicting_public_scope_rejected(workspace, monkeypatch, key, value):
    """拼写错误与互斥的发布配置在启动时明确失败。"""
    monkeypatch.setenv("QRS_PUBLIC_SCOPE", "workspace")
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="QRS_PUBLIC_SCOPE|完整只读"):
        create_app(workspace[0])


def test_empty_workspace_normal_startup_and_safe_health(tmp_path):
    """正常 lifespan 在空目录成功，诊断没有路径、账号或代理地址。"""
    settings = Settings(tmp_path / "backend", tmp_path / "storage")
    settings.ensure_directories()
    with TestClient(create_app(settings)) as client:
        response = client.get("/api/data-health")
        assert response.status_code == 200, response.text
        assert "storage_root" not in response.text
        assert str(tmp_path) not in response.text
        assert client.get("/api/deployments").json() == []


def test_published_deployment_sections(workspace, tmp_path, monkeypatch):
    """公开详情只读取显式发布的观察、绩效摘要及版本，未选中的内容保持不可见。"""
    from dataclasses import replace

    from qrs.api.public_view import publish_public_view
    from qrs.io import write_json
    from qrs.workspace import initialize_workspace

    settings, digest = workspace
    root = tmp_path / "public-view"
    initialize_workspace(root)
    with TestClient(create_app(settings)) as local:
        summary = next(
            r
            for r in local.get("/api/deployments").json()
            if r["deployment_id"] == "first"
        )
    stamp = "2026-12-10T00:00:00Z"
    summary.update(
        account={},
        metadata={},
        latest_equity=836,
        initial_equity=1000,
        latest_fact_at=stamp,
    )
    summary["status"].update(
        revision=1,
        data_revision="published-1",
        readiness=dict(
            phase="preparing",
            alerts=True,
            checks=[
                dict(
                    name="private_source",
                    owner="data",
                    state="failed",
                    evidence="/private/job-log",
                    version="sensitive-reference",
                )
            ],
        ),
    )
    detail = dict(
        deployment_id="first",
        view_id="review-1",
        run_id=None,
        strategy_id=None,
        environment="paper",
        account_key="",
        account_digest="",
        created_at=stamp,
        generated_at=stamp,
        as_of=stamp,
        source_sequence=1,
        source_digest=None,
        health={},
        account={},
        strategy={},
        positions=[],
        candidates=[],
        decisions=[],
        orders=[],
        executions=[],
    )
    row = {"summary": summary, "detail": detail}
    path = root / "selected.json"
    write_json(path, {"deployments": {"first": row}})
    public = replace(settings, workspace_root=root)
    publish_public_view(public, path)
    monkeypatch.setenv("QRS_PUBLIC_WORKSPACE", str(root))
    monkeypatch.setenv("QRS_ACCESS_MODE", "public_readonly")
    with TestClient(create_app(settings)) as reader:
        base = "/api/deployments/first"
        status = reader.get(base + "/status").json()
        overview = reader.get("/api/overview").json()
        assert overview["counts"]["research_feeds"] is None
        assert (
            overview["counts"]["paper_deployments"]
            + overview["counts"]["live_deployments"]
            == 1
        )
        assert overview["experiment_count"] == 0
        assert reader.get("/api/market-watch/pulse").status_code == 403
        assert status["readiness"]["phase"] == "preparing"
        assert status["readiness"]["checks"] == []
        for secret in ("private_source", "private/job-log", "sensitive-reference"):
            assert secret not in reader.get(base + "/status").text
            assert secret not in reader.get("/api/deployments").text
        assert status["capabilities"]["public_sections"] == [
            "observation",
            "performance",
        ]
        assert reader.get(base).json()["view_id"] == "review-1"
        assert reader.get(base + "/performance").json()["equity"] == 836
        assert reader.get(base + "/performance?revision=old").status_code == 409
        assert reader.get("/api/deployments?env=live").json() == []
        assert digest not in reader.get("/api/deployments").text
        for suffix in ("releases", "history", "control", "snapshot", "diagnostics"):
            assert reader.get(base + "/" + suffix).status_code == 404
        for suffix in ("", "/status", "/performance", "/releases"):
            assert reader.get("/api/deployments/second" + suffix).status_code == 404
        row["releases"] = [
            {"release_id": "paper-v1", "created_at": stamp, "sha256": "a" * 64}
        ]
        write_json(path, {"deployments": {"first": row}})
        publish_public_view(public, path)
        assert reader.get(base + "/releases").json()[0]["release_id"] == "paper-v1"
        assert (
            "releases"
            in reader.get(base + "/status").json()["capabilities"]["public_sections"]
        )
        row["releases"][0]["source_experiment_id"] = "unpublished"
        write_json(path, {"deployments": {"first": row}})
        with pytest.raises(ValueError, match="未公开"):
            publish_public_view(public, path)
        assert reader.get(base + "/releases").json()[0]["source_experiment_id"] is None
