"""在独立目录验证关停后交接、原故障复核和恢复三个命令的冻结代码边界。"""

import getpass
import json
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from qrs.cli import deployments
from qrs.deployment.releases import releases


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    """用独立的发布记录和最小子进程入口收集参数，不可触及券商。"""
    app = typer.Typer()
    deployments.register_commands(app)
    dep = tmp_path / "deployments" / "sample"
    bundle = dep / "release_bundles" / "new"
    controls = bundle / "backend/src/qrs/deployment/controls"
    controls.mkdir(parents=True)
    for folder in [controls, *list(controls.parents)[:2]]:
        (folder / "__init__.py").touch()
    for action in ("stopped_activation", "startup_recovery"):
        (controls / f"{action}.py").write_text(
            '''"""回显交接请求，只用于隔离验收。"""
import json, os, sys
from pathlib import Path
assert Path.cwd() == Path(os.environ["QRS_RELEASE_ROOT"]) / "backend/src"
assert os.environ["PYTHONPATH"] == str(Path.cwd())
assert os.environ["QRS_PLUGIN_PATHS"] == ""
assert "QRS_FROZEN_PLUGIN_SNAPSHOT" not in os.environ
request = dict(command=Path(__file__).stem, payload=json.load(sys.stdin))
Path(os.environ["QRS_RUNTIME_ROOT"], "request.json").write_text(json.dumps(request))
'''
        )
    sha = "c" * 64
    (dep / "releases").mkdir()
    (dep / "releases/new.json").write_text(json.dumps(dict(sha256=sha)))
    monkeypatch.setattr(
        releases,
        "verify_release",
        lambda *_: dict(deployment_id="sample", release_id="new"),
    )
    cfg = SimpleNamespace(
        storage_root=tmp_path, runtime_root=tmp_path, workspace_root=None
    )
    monkeypatch.setattr(deployments, "get_settings", lambda: cfg)
    monkeypatch.setenv("QRS_FROZEN_PLUGIN_SNAPSHOT", "stale")
    return app, str(bundle), sha, tmp_path / "request.json"


@pytest.mark.parametrize("pid", [None, 120])
def test_resume_runs_in_registered_target(handoff, pid):
    """两个阶段都绑定原发布、停单序号与明确授权。"""
    app, bundle, sha, path = handoff
    mode = ["--review-only"] if pid is None else ["--waiting-pid", str(pid)]
    result = CliRunner().invoke(
        app,
        ["resume-prepared-startup", bundle, sha, "previous", "5", "--confirm", *mode],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(path.read_text()) == dict(
        command="startup_recovery",
        payload=dict(
            operator=getpass.getuser(),
            sha=sha,
            original="previous",
            sequence=5,
            waiting_pid=pid,
            confirm=True,
        ),
    )


@pytest.mark.parametrize(
    "extra",
    [
        ["--confirm"],
        ["--review-only"],
        ["--waiting-pid", "99"],
        ["--confirm", "--review-only", "--waiting-pid", "99"],
        ["--confirm", "--waiting-pid", "0"],
    ],
)
def test_ambiguous_or_unconfirmed_is_rejected(handoff, extra):
    """禁止缺确认、双重阶段、空阶段与无效进程。"""
    app, bundle, sha, path = handoff
    result = CliRunner().invoke(
        app, ["resume-prepared-startup", bundle, sha, "previous", "5", *extra]
    )
    assert result.exit_code == 2 and not path.exists()
    assert "须明确确认" in result.output


def test_prepared_activation_uses_original_receipt(handoff, tmp_path):
    """盘前签收到首次激活的已有命令保留原始参数和发布摘要。"""
    app, bundle, sha, path = handoff
    review = tmp_path / "review.json"
    review.write_text('{"cash": "123.45"}')
    result = CliRunner().invoke(
        app, ["activate-prepared-cycle", bundle, sha, str(review), "--confirm"]
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(path.read_text()) == dict(
        command="stopped_activation",
        payload=dict(operator=getpass.getuser(), sha256=sha, review={"cash": "123.45"}),
    )


def test_unregistered_target_is_rejected(handoff):
    """即使文件校验通过，发布登记的摘要也必须一致。"""
    app, bundle, _, path = handoff
    result = CliRunner().invoke(
        app,
        [
            "resume-prepared-startup",
            bundle,
            "b" * 64,
            "previous",
            "5",
            "--confirm",
            "--review-only",
        ],
    )
    assert result.exit_code == 2 and not path.exists()
    assert "原发布登记" in result.output
