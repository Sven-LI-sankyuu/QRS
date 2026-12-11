"""验证工作区登记与查询之间的边界，覆盖未跟踪资源、定义去重和公开范围。"""

import json
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from qrs.api.app import create_app
from qrs.api.public_view import validate_public_view
from qrs.config import get_settings
from qrs.plugins import RegisteredEntry
from qrs.storage.plugin_snapshots import freeze_plugins, plugin_references
from qrs.workspace import initialize_workspace, register


def test_registered_package_is_read_without_loading(tmp_path, monkeypatch):
    """浏览、刷新和冻结分别使用正确的源码，未提交的包资源同样参与摘要。"""
    root = tmp_path / "work"
    monkeypatch.delenv("QRS_STORAGE_ROOT", raising=False)
    monkeypatch.setenv("QRS_WORKSPACE", str(root))
    initialize_workspace(root, with_examples=True)
    settings = get_settings()
    folder = root / "strategies/channel"
    (folder / "strategy.py").rename(folder / "__init__.py")
    marker = root / "qrs-workspace.json"
    spec = json.loads(marker.read_text())
    spec["entries"]["strategy"]["example_channel"]["source"] = "strategies/channel"
    marker.write_text(json.dumps(spec))
    (folder / "label.txt").write_text("未跟踪资源")
    first = register(settings, "strategy", "example_channel")["version"]
    subprocess.run(
        [
            "git",
            "-C",
            root,
            "-c",
            "user.name=QRS Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "独立研究版本",
        ],
        check=True,
        capture_output=True,
    )
    assert register(settings, "strategy", "example_channel")["version"] == first
    (folder / "__init__.py").write_text('raise RuntimeError("正在编辑的模块被导入")')
    with pytest.raises(ValueError, match="显式刷新"):
        freeze_plugins(
            settings, identities=plugin_references({"strategy_id": "example_channel"})
        )

    def forbid_load(*args):
        """读取页面不能装载已登记的工厂。"""
        raise AssertionError("浏览时加载了工厂")

    monkeypatch.setattr(RegisteredEntry, "load", forbid_load)
    with TestClient(create_app(settings)) as client:
        assert (
            client.get("/api/strategies/example_channel").json()["definition_version"]
            == first
        )
        assert any(
            s["strategy_id"] == "example_channel"
            for s in client.get("/api/strategies").json()
        )
    (root / ".qrs").mkdir(exist_ok=True)
    (root / ".qrs/local-only").write_text("synthetic")
    spec["entries"]["strategy"]["example_channel"]["files"] = [".qrs/local-only"]
    marker.write_text(json.dumps(spec))
    with pytest.raises(ValueError, match="秘密"):
        register(settings, "strategy", "example_channel")


def test_public_scope_rejects_hidden_relation():
    """即使关联出现在嵌套响应中也只能指向已发布对象。"""
    with pytest.raises(ValueError, match="未公开"):
        validate_public_view(
            {
                "runs": {
                    "public": {"summary": {"run_id": "public", "retry_of": "hidden"}}
                }
            }
        )


def test_api_import_before_workspace_init(tmp_path):
    """干净安装可以导入查询与读取接口合同，启动服务时才要求已初始化工作区。"""
    workspace = tmp_path / "missing"
    script = """
from pathlib import Path
from fastapi.testclient import TestClient
from qrs.api import app
from qrs.api.app import app as default_app
from qrs.api.queries import QueryService
import os
import pytest

root = Path(os.environ["QRS_WORKSPACE"])
assert app is default_app and "/health" in app.openapi()["paths"]
assert not root.exists()
with pytest.raises(ValueError, match="工作区尚未初始化"):
    with TestClient(app):
        pass
assert not root.exists()
"""
    subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "QRS_WORKSPACE": str(workspace)},
        check=True,
    )


def test_retirement_preserves_exact_version(tmp_path, monkeypatch):
    """撤下指定版本后目录和新冻结不可见，历史冻结仍可复核并可显式重新登记。"""
    from qrs.storage.plugin_snapshots import verify_plugin_snapshot
    from qrs.storage.workspace_sources import records, snapshot_root
    from qrs.workspace import retire

    root = tmp_path / "work"
    monkeypatch.delenv("QRS_STORAGE_ROOT", raising=False)
    monkeypatch.setenv("QRS_WORKSPACE", str(root))
    initialize_workspace(root, with_examples=True)
    settings = get_settings()
    version = register(settings, "strategy", "example_channel")["version"]
    with pytest.raises(ValueError, match="版本不符"):
        retire(settings, "strategy", "example_channel", "0" * 64)
    for _ in range(2):
        assert (
            retire(settings, "strategy", "example_channel", version)["status"]
            == "retired"
        )
    assert "example_channel" not in records(settings, "qrs.strategy_plugins")
    verify_plugin_snapshot(
        snapshot_root(settings) / version / "manifest.json", expected_digest=version
    )
    assert register(settings, "strategy", "example_channel")["version"] == version


@pytest.mark.parametrize(
    "kind,group",
    [("engine", "qrs.backtest_engines"), ("broker", "qrs.broker_adapters")],
)
def test_local_execution_extension_survives_edit(tmp_path, monkeypatch, kind, group):
    """两类入口分别登记、选择与冻结，在隔离子进程中执行旧版本。"""
    from qrs.storage.plugin_snapshots import verify_plugin_snapshot

    root = tmp_path / "work"
    monkeypatch.setenv("QRS_WORKSPACE", str(root))
    monkeypatch.delenv("QRS_STORAGE_ROOT", raising=False)
    initialize_workspace(root)
    settings = get_settings()
    name = "local_" + kind
    source = root / "extensions" / (name + ".py")
    source.parent.mkdir(exist_ok=True)
    if kind == "broker":
        implementation = """
from qrs.brokers.adapters.simulated.broker import PaperSimBroker

class LocalBroker(PaperSimBroker):
    adapter_id = 'local_broker'

def register(**parameters):
    return LocalBroker(**parameters)
"""
        selected = {"broker": {"kind": name}}
        check = """
from qrs.brokers.registry import create_broker
from qrs.brokers.contracts import BrokerSymbolSpec
from pathlib import Path
spec = BrokerSymbolSpec(symbol="A", contract_size=1, volume_min=1, volume_step=1,
                        price_tick=".01", currency="USD")
broker=create_broker("local_broker", database=Path(sys.argv[1])/"broker.db",
                    symbols={"A":spec}, initial_cash=750)
broker.connect()
assert broker.adapter_id=="local_broker" and broker.account_snapshot().cash==750
broker.disconnect()
"""
    else:
        implementation = """from qrs.experiment.backtest.contracts import BacktestResult
from pandas import DataFrame

def register(settings, config):
    return BacktestResult({"sample": 42}, *(DataFrame() for _ in range(8)), [])
"""
        selected = {"engine": name}
        check = """
from qrs.plugins import plugin_entries
from qrs.experiment.backtest.contracts import BacktestResult
result=plugin_entries("qrs.backtest_engines")["local_engine"].load()(None,None)
assert isinstance(result,BacktestResult) and result.metrics["sample"]==42
"""
    source.write_text(implementation)
    path = root / "qrs-workspace.json"
    spec = json.loads(path.read_text())
    spec["entries"].setdefault(kind, {})[name] = {
        "source": str(source.relative_to(root))
    }
    path.write_text(json.dumps(spec))
    register(settings, kind, name)
    reference = freeze_plugins(settings, identities=plugin_references(selected))
    snapshot = (
        settings.storage_root
        / "plugin_snapshots"
        / reference["sha256"]
        / "manifest.json"
    )
    assert [
        (p["name"], p["group"]) for p in verify_plugin_snapshot(snapshot)["plugins"]
    ] == [(name, group)]
    source.write_text("raise AssertionError('edited source loaded')")
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", "import sys\n" + check, str(tmp_path)],
        check=True,
        env={
            **os.environ,
            "QRS_FROZEN_PLUGIN_SNAPSHOT": str(snapshot),
            "QRS_PLUGIN_PATHS": "",
        },
    )
