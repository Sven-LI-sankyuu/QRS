"""升级及移除原安装后恢复插件 A，并核验资源、依赖和篡改拒绝行为。"""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from importlib.metadata import EntryPoint

import pytest
from support.paths import BACKEND_ROOT

from qrs.config import Settings
from qrs.plugins import _discover, plugin_entries
from qrs.storage.plugin_snapshots import freeze_plugins, verify_plugin_snapshot


def test_example_strategy_entry(monkeypatch):
    """从公开模板声明的包入口加载策略，核对实际默认参数和执行实现。"""
    root = BACKEND_ROOT.parent / "workspaces/examples/custom_strategy_plugin"
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    group = "qrs.strategy_plugins"
    ((name, value),) = project["entry-points"][group].items()
    monkeypatch.syspath_prepend(str(root / "src"))
    definition, implementation, model = EntryPoint(name, value, group).load()()
    assert definition.strategy_id == name
    params = model(**definition.default_parameters, capital=10000, gross_exposure=1)
    assert (params.top_n, params.rank_buffer) == (5, 1)
    assert implementation.requires_canonical_bundle


def test_plugin_snapshot_survives_removed_installation(tmp_path, monkeypatch):
    """移除原安装与资源后，独立子进程只读取冻结内容并拒绝被篡改源码。"""
    backend = BACKEND_ROOT
    original = tmp_path / "installed"
    original.mkdir()
    package = original / "qrs_example_factor"
    shutil.copytree(
        backend.parent
        / "workspaces/examples/custom_factor_plugin"
        / "src/qrs_example_factor",
        package,
    )
    (package / "resource.json").write_text('{"scale": 3}')
    info = original / "qrs_example_factor-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.3\nName: qrs-example-factor\nVersion: 0.1.0\n"
    )
    (info / "entry_points.txt").write_text(
        "[qrs.factor_plugins]\nexample_momentum = qrs_example_factor:register\n"
    )
    monkeypatch.setenv("QRS_PLUGIN_PATHS", str(original))
    monkeypatch.delenv("QRS_FROZEN_PLUGIN_SNAPSHOT", raising=False)
    monkeypatch.syspath_prepend(str(original))
    _discover.cache_clear()

    assert "example_momentum" in plugin_entries("qrs.factor_plugins")
    settings = Settings(backend, tmp_path / "storage")
    settings.ensure_directories()
    reference = freeze_plugins(settings)
    snapshot = settings.storage_root / "plugin_snapshots" / reference["sha256"]
    manifest = verify_plugin_snapshot(snapshot / "manifest.json")
    assert manifest["plugins"][0]["version"] == "0.1.0"
    assert "src/qrs_example_factor/resource.json" in manifest["files"]
    (package / "__init__.py").write_text("raise RuntimeError('升级后的错误实现')")
    shutil.rmtree(original)
    script = """
import json,sys
sys.path.insert(0,sys.argv[1])
from qrs.factor.definition.registry import get_factor
from importlib.resources import files
from importlib.metadata import version
from qrs.config import Settings
from qrs.storage.plugin_snapshots import freeze_plugins
from pathlib import Path
factor=get_factor('example_momentum')
import qrs_example_factor
import pandas as pd
from datetime import time
from qrs.factor.definition.base import FactorContext
values=factor.compute(
    {'TEST':pd.DataFrame({'date':pd.to_datetime(['2024-01-02','2024-01-03','2024-01-04']),
                          'close':[100.0,110.0,121.0]})},
    factor.parameter_model(lookback=2,skip_recent=0),
    FactorContext('America/New_York',time(16)),
)
assert set(values['factor_id'])=={'example_momentum'}
assert set(values['factor_key'])=={'example_momentum'}
assert abs(values['value'].iloc[-1]-0.21)<1e-12
restored=freeze_plugins(Settings(Path(sys.argv[1]).parent,Path(sys.argv[2])))
manifest=Path(__import__('os').environ['QRS_FROZEN_PLUGIN_SNAPSHOT'])
assert restored['sha256']==manifest.parent.name
print(json.dumps([factor.definition.name,json.loads(files(qrs_example_factor).joinpath('resource.json').read_text()),version('qrs-example-factor')]))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            script,
            str(backend / "src"),
            str(tmp_path / "restored"),
        ],
        env=dict(
            os.environ,
            QRS_PLUGIN_PATHS="",
            QRS_FROZEN_PLUGIN_SNAPSHOT=str(snapshot / "manifest.json"),
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == ["插件价格动量", {"scale": 3}, "0.1.0"]
    resource = snapshot / "src/qrs_example_factor/resource.json"
    resource.chmod(0o644)
    resource.write_text('{"scale": 99}')
    with pytest.raises(ValueError, match="摘要不一致"):
        verify_plugin_snapshot(snapshot / "manifest.json")
    _discover.cache_clear()


def test_git_source_restores_old_commit_and_shared_tools(tmp_path):
    """当前提交升级后，旧 Git 实验仍读取原代码及入库工具，结束后不残留检出。"""
    from qrs.io import detect_code_revision, sha256_file, write_json
    from qrs.storage.source_snapshots import frozen_source_tree

    project = tmp_path / "project"
    backend = project / "backend"
    service = backend / "src/qrs/experiment/runs/service.py"
    service.parent.mkdir(parents=True)
    service.write_text('"""冻结版本一。"""\nVERSION = 1\n')
    (service.parents[1] / "config.py").write_text('"""冻结配置。"""\n')
    (backend / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
    (backend / "uv.lock").write_text("version = 1\n")
    tool = project / ".agents/skills/qrs-backtest-ingest/scripts/check.py"
    tool.parent.mkdir(parents=True)
    tool.write_text('"""共享入库工具。"""\n')

    def git(*arguments):
        """仅操作测试新建仓库，提交作者为合成身份。"""
        return subprocess.run(
            ["git", *arguments], cwd=project, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "--initial-branch=main")
    git("config", "user.name", "QRS test")
    git("config", "user.email", "fixture@example.invalid")
    git("add", ".")
    git("commit", "-m", "frozen fixture")
    original = git("rev-parse", "HEAD")
    service.write_text('"""升级版本二。"""\nVERSION = 2\n')
    git("add", ".")
    git("commit", "-m", "updated fixture")
    current = git("rev-parse", "HEAD")
    settings = Settings(backend, tmp_path / "storage")
    experiment = settings.experiments_root / "frozen"
    write_json(
        experiment / "source_ref.json",
        {
            "kind": "git_commit",
            "code_revision": "git:" + original,
            "uv_lock_sha256": sha256_file(backend / "uv.lock"),
        },
    )
    with frozen_source_tree(settings, experiment, "git:" + original) as source:
        assert "VERSION = 1" in (source / service.relative_to(backend)).read_text()
        assert (source.parent / tool.relative_to(project)).is_file()
        assert detect_code_revision(source) == "git:" + original
    assert git("rev-parse", "HEAD") == current
    assert "VERSION = 2" in service.read_text()
    assert git("worktree", "list", "--porcelain").count("worktree ") == 1


def test_snapshot_publish_and_recovery(tmp_path, monkeypatch):
    """模拟重命名权限约束、设权失败、断电残留及并发复用。"""
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    from qrs.io import source_digest, write_yaml
    from qrs.storage.source_snapshots import resolve_source, write_source_reference

    backend = tmp_path / "backend"
    (backend / "src").mkdir(parents=True)
    for name in ("pyproject.toml", "uv.lock", "src/fixture.py"):
        (backend / name).write_text("# fixture")
    settings = Settings(backend, tmp_path / "storage")
    settings.ensure_directories()
    digest = source_digest(backend)
    revision = "source-sha256:" + digest
    target = settings.storage_root / "source_snapshots" / digest
    rename, chmod = Path.rename, Path.chmod
    published = []

    def move(path, destination):
        """普通用户须从可写根目录发布。"""
        if destination == target:
            assert path.stat().st_mode & 0o200
            published.append(path)
        return rename(path, destination)

    def fail(path, mode):
        """模拟重命名成功后的异常。"""
        if path == target and mode == 0o555:
            raise PermissionError("fixture")
        chmod(path, mode)

    def publish(index):
        """每个实验写入独立指针。"""
        folder = tmp_path / str(index)
        write_yaml(folder / "experiment.yaml", {})
        write_source_reference(settings, folder, revision)
        return resolve_source(settings, folder, revision)

    monkeypatch.setattr(Path, "rename", move)
    monkeypatch.setattr(Path, "chmod", fail)
    with pytest.raises(PermissionError):
        publish(0)
    assert not target.exists()
    assert not (tmp_path / "0/source_ref.json").exists()
    monkeypatch.setattr(Path, "chmod", chmod)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(publish, [1, 2])) == [target, target]
    assert len(published) == 2
    target.chmod(0o700)
    with pytest.raises(ValueError, match="可写"):
        resolve_source(settings, tmp_path / "1", revision)
    assert publish(3) == target
    assert not target.stat().st_mode & 0o222
    member = target / "src/fixture.py"
    member.chmod(0o644)
    with pytest.raises(ValueError, match="可写"):
        publish(4)
    assert member.read_text() == "# fixture"
    for path in (target, target / "src"):
        path.chmod(0o755)
