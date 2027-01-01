"""用独立工作区验证实盘归属、观察占位执行限制和可重试补绑。"""

import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from support.broker_fixtures import registered_manifest

from qrs.config import get_settings
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.strategy_binding import validate_bound_observation
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
from qrs.io import read_yaml, write_json, write_yaml
from qrs.workspace import initialize_workspace, register, retire


@pytest.fixture
def registered_observer(tmp_path, monkeypatch):
    """经正式登记入口创建无执行模式的公开合成策略。"""
    root = tmp_path / "work"
    monkeypatch.setenv("QRS_WORKSPACE", str(root))
    monkeypatch.delenv("QRS_STORAGE_ROOT", raising=False)
    initialize_workspace(root, with_examples=True)
    path = root / "strategies/channel/strategy.py"
    source = path.read_text().replace(
        '"name": "工作区通道突破"',
        '"name": "合成观察归属", "compatibility": '
        'definition.compatibility.model_copy(update={"modes": []})',
    )
    path.write_text(source)
    settings = get_settings()
    version = register(settings, "strategy", "example_channel")["version"]
    return settings, version


def _instance():
    """生成仅用于临时目录的旧实盘报表身份。"""
    return Deployment(
        deployment_id="observer",
        name="合成观察",
        environment="live",
        account_digest=hashlib.sha256(b"synthetic-observer").hexdigest()[:20],
        started_at=datetime(2026, 1, 2, tzinfo=UTC),
        baseline_at=datetime(2026, 1, 1, tzinfo=UTC),
        currency="USD",
        metadata={"observation_source": "statement"},
    )


def test_live_creation_requires_target_registration(registered_observer, tmp_path):
    """缺失和未知身份无登记写入，目标工作区的观察占位可正式创建。"""
    settings, version = registered_observer
    registry = Deployments(settings)
    instance = _instance()
    with pytest.raises(ValueError, match="正式登记"):
        registry.create(instance)
    with pytest.raises(ValueError, match="未知 strategy_id"):
        registry.create(instance.model_copy(update={"strategy_id": "unknown"}))
    assert not list(registry.root.glob("*/deployment.json"))
    bound = instance.model_copy(update={"strategy_id": "example_channel"})
    assert registry.create(bound) == bound
    with pytest.raises(ValueError, match="实盘部署仍引用"):
        retire(settings, "strategy", "example_channel", version)
    other = Deployments(replace(settings, storage_root=tmp_path / "other"))
    with pytest.raises(ValueError, match="未知 strategy_id"):
        other.create(bound)


def test_binding_recovers_partial_write_and_preserves_facts(
    registered_observer,
    monkeypatch,
):
    """在当前登记写完后模拟清单同步失败，重试保留原件、事件和经济事实。"""
    settings, _ = registered_observer
    registry, previous = Deployments(settings), _instance()
    directory = registry.directory(previous.deployment_id)
    path = directory / "deployment.json"
    write_json(path, previous.model_dump(mode="json"))
    original = path.read_bytes()
    mirror = settings.workspace_root / "deployments/observer/registration.yaml"
    write_yaml(mirror, previous.model_dump(mode="json"))
    old_mirror = mirror.read_bytes()
    facts = directory / "account-facts.bin"
    facts.write_bytes(b"original equity, cash flows and closed gate")
    published = {
        "instance": previous.model_dump(mode="json"),
        "execution_view": {"observation_source": "statement"},
    }
    monkeypatch.setattr(
        "qrs.deployment.query.trading_status.published_status", lambda *_: published
    )
    import qrs.deployment.definition.strategy_binding as binding

    with pytest.raises(ValueError, match="账户摘要"):
        registry.bind_strategy("observer", "example_channel", "0" * 20, mirror)
    assert path.read_bytes() == original
    real_write = binding.write_yaml
    monkeypatch.setattr(binding, "write_yaml", Mock(side_effect=OSError("interrupted")))
    with pytest.raises(OSError, match="interrupted"):
        registry.bind_strategy(
            "observer", "example_channel", previous.account_digest, mirror
        )
    assert read_yaml(mirror)["strategy_id"] is None
    monkeypatch.setattr(binding, "write_yaml", real_write)
    first = registry.bind_strategy(
        "observer", "example_channel", previous.account_digest, mirror
    )
    assert (
        registry.bind_strategy(
            "observer", "example_channel", previous.account_digest, mirror
        )
        == first
    )
    current = registry.get("observer")
    assert current == previous.model_copy(update={"strategy_id": "example_channel"})
    assert read_yaml(mirror)["strategy_id"] == "example_channel"
    assert (directory / "strategy-binding.before.json").read_bytes() == original
    assert (directory / "strategy-binding.registration.yaml").read_bytes() == old_mirror
    assert facts.read_bytes() == b"original equity, cash flows and closed gate"
    validate_bound_observation(registry, current, published["instance"])
    with pytest.raises(ValueError, match="观察与补绑前"):
        validate_bound_observation(
            registry,
            current,
            previous.model_copy(update={"currency": "EUR"}).model_dump(mode="json"),
        )


def test_statement_receipt_move_preserves_binding(registered_observer, monkeypatch):
    """只读恢复凭证有迁移证据后能读原观察代。历史原件和其余登记字段必须一致。"""
    settings, _ = registered_observer
    registry, previous = Deployments(settings), _instance()
    current_root = settings.workspace_root.resolve()
    old_root = current_root.parent / "previous"
    relative = "deployments/observer/restoration.json"
    previous.metadata["restoration_receipt"] = str(old_root / relative)
    directory = registry.directory("observer")
    path = directory / "deployment.json"
    write_json(path, previous.model_dump(mode="json"))
    original = path.read_bytes()
    public = {
        "instance": previous.model_dump(mode="json"),
        "execution_view": {"observation_source": "statement"},
    }
    monkeypatch.setattr(
        "qrs.deployment.query.trading_status.published_status", lambda *_: public
    )
    args = ("observer", "example_channel", previous.account_digest, None)
    event = registry.bind_strategy(*args)
    bound = registry.get("observer")
    public["instance"] = bound.model_dump(mode="json")
    receipt = current_root / relative
    write_json(receipt, {"orders_enabled": False})
    moved = bound.model_copy(deep=True)
    moved.metadata["restoration_receipt"] = str(receipt)
    write_json(path, moved.model_dump(mode="json"))

    def check():
        """与历史发布逐项比对。"""
        validate_bound_observation(
            registry, registry.get("observer"), public["instance"]
        )

    with pytest.raises(ValueError):
        check()
    proof = {
        "previous_workspace": str(old_root),
        "workspace": str(current_root),
        "before_sha256": hashlib.sha256(original).hexdigest(),
        "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
    }
    evidence = directory / "restoration-move.json"
    for key in proof:
        write_json(evidence, {**proof, key: str(current_root / "wrong")})
        with pytest.raises(ValueError):
            check()
    write_json(evidence, proof)
    check()
    validate_bound_observation(registry, moved, previous.model_dump(mode="json"))
    assert registry.bind_strategy(*args) == event
    assert (directory / "strategy-binding.before.json").read_bytes() == original
    for change in (
        {"currency": "EUR"},
        {"metadata": {**moved.metadata, "restoration_receipt": str(current_root)}},
        {"metadata": {**moved.metadata, "extra": True}},
    ):
        with pytest.raises(ValueError):
            validate_bound_observation(
                registry, moved.model_copy(update=change), public["instance"]
            )
    write_json(receipt, {"orders_enabled": True})
    with pytest.raises(ValueError):
        check()


def test_placeholder_execution_fails_before_broker(registered_observer, tmp_path):
    """冻结发布、注入券商与自动执行均在任何连接及发送前拒绝占位策略。"""
    settings, _ = registered_observer
    _, manifest = registered_manifest(tmp_path / "paper")
    invalid = manifest.model_copy(update={"strategy_id": "example_channel"})
    broker = Mock()
    with pytest.raises(ValueError, match="未开放执行模式"):
        BrokerDeploymentSession(settings, invalid, broker=broker)
    with pytest.raises(ValueError, match="未开放执行模式"):
        invalid.create_broker(settings)
    from qrs.deployment.releases.releases import prepare_release

    config = tmp_path / "execution.yaml"
    write_yaml(config, invalid.model_dump(mode="json"))
    with pytest.raises(ValueError, match="未开放执行模式"):
        prepare_release(settings, config, tmp_path / "release")
    assert not (tmp_path / "release").exists()
    broker.connect.assert_not_called()
    broker.place_order.assert_not_called()


def test_paper_observer_after_strategy_archive(registered_observer, tmp_path):
    """原策略归档后按原登记冻结无策略输入的只读包，走子进程回读，不能切换到发送。"""
    import json
    import sqlite3
    import subprocess
    import sys
    from contextlib import closing

    from qrs.deployment.observation.broker_observation import account_database
    from qrs.deployment.observation.observation_duty import frozen_observer
    from qrs.deployment.releases.releases import prepare_release, start_release

    settings, _ = registered_observer
    local, manifest = registered_manifest(tmp_path / "paper")
    deployment = (
        Deployments(local)
        .get(manifest.deployment_id)
        .model_copy(update={"strategy_id": "example_channel"})
    )
    registry = Deployments(settings)
    registry.create(deployment)
    data = manifest.model_dump(mode="json")
    data.update(
        strategy_id=deployment.strategy_id,
        observation_only=True,
        execution_policy={"allow_order_submission": False},
    )
    plan = tmp_path / "observe.yaml"
    write_yaml(plan, data)
    (settings.workspace_root / "strategies/channel").rename(tmp_path / "archived")
    folder = registry.directory(deployment.deployment_id)
    target = folder / "frozen" / manifest.release_id
    receipt = prepare_release(settings, plan, target)
    assert not (target / "backend/src/qrs/_frozen_plugins").exists()
    assert (
        frozen_observer(settings, deployment, manifest.release_id) == receipt["sha256"]
    )
    with pytest.raises(PermissionError, match="release_order_submission_disabled"):
        start_release(settings, target, receipt["sha256"], execute=True)
    assert not account_database(settings, deployment).exists()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "qrs.cli.app",
            "deployment",
            "observe-release",
            str(target),
            receipt["sha256"],
            "--once",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    with closing(
        sqlite3.connect(
            account_database(settings, deployment).as_uri() + "?mode=ro", uri=True
        )
    ) as db:
        rows = [
            json.loads(body)
            for (body,) in db.execute("select body from broker_observations")
        ]
        # 连接核对和本次轮询各有一条观察，模拟券商只声明自身管理的范围。
        assert len(rows) == 2
        for snapshot in rows:
            assert snapshot["positions_complete"] is False
            assert snapshot["observer_pid"] and snapshot["account"]["cash"] == "1000"
            assert not snapshot["open_orders"] and not snapshot["positions"]
            assert snapshot["release_id"] == manifest.release_id
        assert not db.execute("select 1 from active_sender").fetchall()
        assert not db.execute("select 1 from broker_submissions").fetchall()
    write_yaml(
        plan, dict(data, strategy_parameters={"capital": 1000}, release_id="with-rules")
    )
    with pytest.raises(ValueError, match="源码或资源缺失"):
        prepare_release(settings, plan, folder / "frozen/with-rules")
