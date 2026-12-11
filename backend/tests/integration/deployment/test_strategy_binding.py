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
