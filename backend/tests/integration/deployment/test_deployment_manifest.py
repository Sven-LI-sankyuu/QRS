"""验证统一清单、相对路径、旧配置兼容及 MT5 资源冲突。"""

import pytest
import yaml
from pydantic import ValidationError
from support.broker_fixtures import registered_manifest
from support.paths import BACKEND_ROOT

from qrs.deployment.controls.account_owner import change_owner
from qrs.deployment.definition.deployments import visible_deployments
from qrs.deployment.definition.manifest import (
    DeploymentManifest,
    load_deployment_manifest,
)
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession


def test_manifest_roundtrip_relative_paths_and_credentials(tmp_path, monkeypatch):
    """清单路径与调用目录无关，未知字段和缺少秘密引用直接失败。"""
    settings, manifest = registered_manifest(tmp_path)
    raw = manifest.model_dump(mode="json")
    raw["broker"]["parameters"]["database"] = "state/paper.db"
    path = tmp_path / "deployment.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    loaded = load_deployment_manifest(path)
    assert loaded.broker.parameters["database"] == str(tmp_path / "state/paper.db")
    assert loaded.create_broker(settings).account_snapshot().cash == 1000
    with pytest.raises(ValidationError):
        DeploymentManifest.model_validate({**raw, "unknown": True})
    raw["broker"] = dict(
        kind="mt5", environment_variables={"token": "STAGE4_MISSING_TOKEN"}
    )
    monkeypatch.delenv("STAGE4_MISSING_TOKEN", raising=False)
    with pytest.raises(ValueError, match="缺少券商凭据"):
        DeploymentManifest.model_validate(raw).create_broker(settings)


def test_manifest_public_visibility_and_release_immutability(tmp_path):
    """公开范围由统一清单生效，同一发布身份不能静默更改风险参数。"""
    settings, manifest = registered_manifest(tmp_path)
    directory = settings.backend_root / "configs/deployments"
    directory.mkdir(parents=True)
    path = directory / f"{manifest.deployment_id}.yaml"
    raw = manifest.model_dump(mode="json")
    raw["observation"]["public"] = True
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert visible_deployments(settings) == {manifest.deployment_id}
    raw["observation"]["public"] = False
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert visible_deployments(settings) == set()
    BrokerDeploymentSession(settings, manifest)
    modified = manifest.model_copy(
        update={
            "risk_limits": manifest.risk_limits.model_copy(
                update={"max_order_notional": 100}
            )
        }
    )
    with pytest.raises(ValueError, match="frozen_release_manifest_conflict"):
        BrokerDeploymentSession(settings, modified)


def test_release_audit_binds_code_and_refuses_a_second_writer(tmp_path):
    """同一发布身份只能指向一份代码，查询收据对应实际冻结文件。"""

    from qrs.config import Settings
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.releases.releases import prepare_release, verify_release

    local, manifest = registered_manifest(tmp_path)
    settings = Settings(BACKEND_ROOT, local.storage_root)
    source = tmp_path / "deployment.yaml"
    source.write_text(yaml.safe_dump(manifest.model_dump(mode="json")))
    frozen = tmp_path / "release"
    with pytest.raises(ValidationError, match="gross_exposure"):
        prepare_release(settings, source, frozen)
    assert not frozen.exists()
    manifest = manifest.model_copy(
        update={
            "strategy_parameters": {"capital": 1000, "gross_exposure": 1},
            "symbols": ("TEST",),
        }
    )
    source.write_text(yaml.safe_dump(manifest.model_dump(mode="json")))
    receipt = prepare_release(settings, source, frozen)
    assert (
        verify_release(frozen, receipt["sha256"])["release_id"] == manifest.release_id
    )
    rows = Deployments(settings).releases(manifest.deployment_id)
    assert [row["sha256"] for row in rows] == [receipt["sha256"]]
    assert rows[0]["execution_policy"] == manifest.execution_policy.model_dump()
    changed = manifest.model_copy(
        update={"strategy_parameters": {"capital": 1000, "gross_exposure": 0.9}}
    )
    source.write_text(yaml.safe_dump(changed.model_dump(mode="json")))
    with pytest.raises(ValueError, match="已冻结其他内容"):
        prepare_release(settings, source, tmp_path / "conflict")
    first, second = (BrokerDeploymentSession(local, manifest) for _ in range(2))
    first.connect()
    second.connect()
    try:
        change_owner(first, "claim", None)
        first.arm(confirm=True)
        with pytest.raises(RuntimeError, match="已有写入者"):
            second.arm(confirm=True)
        second.observe()
        import json
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(first.database)) as db:
            state = db.execute(
                "SELECT body FROM broker_runtime_status WHERE id=1"
            ).fetchone()
            assert json.loads(state[0])["armed"] is True
    finally:
        second.disconnect()
        first.disconnect()
    cache = frozen / "__pycache__"
    cache.mkdir()
    with pytest.raises(ValueError, match="字节码缓存"):
        verify_release(frozen, receipt["sha256"])
    cache.rmdir()
    (frozen / "deployment.yaml").write_text("{}")
    with pytest.raises(ValueError, match="内容已改变"):
        verify_release(frozen, receipt["sha256"])


def test_freeze_must_verify_protection_before_first_order(tmp_path, monkeypatch):
    """删除后续所需止损或改单，正式入口必须在创建模拟账本前失败。"""
    from qrs.brokers.adapters.simulated.broker import PaperSimBroker
    from qrs.brokers.contracts import BrokerCapabilities
    from qrs.config import Settings
    from qrs.deployment.releases.releases import prepare_release
    from qrs.strategy.definition import registry

    local, manifest = registered_manifest(tmp_path)
    settings = Settings(BACKEND_ROOT, local.storage_root)
    raw = manifest.model_dump(mode="json")
    raw.update(
        symbols=["TEST"], strategy_parameters=dict(capital=1000, gross_exposure=1)
    )
    source = tmp_path / "deployment.yaml"
    source.write_text(yaml.safe_dump(raw))
    definition, _, parameters = registry.get_strategy(manifest.strategy_id)

    class Protected:
        """第一笔限价成交后必须同票调整减仓止损。"""

        required_order_types = ("limit", "stop")
        requires_order_modification = True

    monkeypatch.setattr(
        registry, "get_strategy", lambda _: (definition, Protected, parameters)
    )
    for caps, reason in [
        (BrokerCapabilities(order_types=("limit",)), "stop"),
        (BrokerCapabilities(order_types=("limit", "stop")), "同票修改"),
    ]:
        monkeypatch.setattr(
            PaperSimBroker, "configured_capabilities", staticmethod(lambda _, v=caps: v)
        )
        with pytest.raises(ValueError, match=reason):
            prepare_release(settings, source, tmp_path / "frozen")
        assert (
            not (tmp_path / "frozen").exists()
            and not (tmp_path / "paper.sqlite3").exists()
        )


def test_authorized_observation_shares_status_commit(runtime_factory, monkeypatch):
    """注入独立状态写入阻塞。已持锁账户仍须同步更新观察、运行状态并执行风险检查。"""
    import json
    import sqlite3
    from contextlib import closing
    from datetime import timedelta
    from unittest.mock import Mock

    fixture = runtime_factory(object())
    session = fixture.session
    try:
        fixture.clock.advance(fixture.clock.now() + timedelta(seconds=1))
        risk = Mock(wraps=session.check_account_risk)
        monkeypatch.setattr(session, "check_account_risk", risk)
        with monkeypatch.context() as scoped:
            scoped.setattr(
                session,
                "_write_runtime_status",
                Mock(side_effect=AssertionError("重复写入")),
            )
            result = session.observe()
        risk.assert_called_once()
        with closing(sqlite3.connect(session.database)) as db:
            state = json.loads(
                db.execute(
                    "SELECT body FROM broker_runtime_status WHERE id=1"
                ).fetchone()[0]
            )
            observed = json.loads(
                db.execute(
                    "SELECT body FROM broker_observations ORDER BY at DESC LIMIT 1"
                ).fetchone()[0]
            )
        assert state["armed"] and state["updated_at"] == fixture.clock.now().isoformat()
        assert session.broker.capabilities().positions_scoped
        assert observed == result and observed["positions_complete"] is False
    finally:
        session.disconnect()
