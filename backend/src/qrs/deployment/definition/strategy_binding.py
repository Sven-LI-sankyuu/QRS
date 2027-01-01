"""为既有报表观察补齐策略归属，原件和绑定事件共同限定历史读取。

操作只允许空身份补绑，先保存原件与意图，再更新当前登记和可选工作区清单。
中断后重复相同操作可完成剩余写入，历史观察代与账户事实始终保留原文。
"""

import hashlib
import os
import tempfile
from pathlib import Path

from qrs.io import read_json, read_yaml, sha256_file, write_yaml
from qrs.storage.atomic import atomic_json, utc_now
from qrs.storage.locking import exclusive_lock

from .deployment_registry import Deployment


def _backup(path, content):
    """首次独占保存准确字节；重试要求原件一致。"""
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError("策略补绑备份与原登记不符")
        return
    descriptor, name = tempfile.mkstemp(prefix=".binding-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o400)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(name, path)
    finally:
        os.unlink(name)


def _verify_receipt_move(registry, bound, instance, before_sha256):
    """凭独立交接记录核对报表凭证。只允许工作区根路径改变。"""
    root = registry.settings.workspace_root
    source = bound.metadata.get("restoration_receipt")
    directory = registry.directory(bound.deployment_id)
    if (
        not root
        or not source
        or bound.metadata.get("observation_source") != "statement"
    ):
        raise ValueError("报表恢复凭证缺少工作区或原登记")
    proof = read_json(directory / "restoration-move.json")
    if not isinstance(proof.get("previous_workspace"), str):
        raise ValueError("报表恢复凭证缺少原工作区")
    old = Path(proof["previous_workspace"])
    root = root.resolve()
    relative = Path(source).relative_to(old)
    receipt = root / relative
    if (
        not old.is_absolute()
        or old == root
        or ".." in relative.parts
        or receipt.resolve() != receipt
        or proof.get("workspace") != str(root)
        or proof.get("before_sha256") != before_sha256
        or bound.model_copy(
            update={"metadata": {**bound.metadata, "restoration_receipt": str(receipt)}}
        )
        != instance
        or sha256_file(receipt) != proof.get("receipt_sha256")
    ):
        raise ValueError("只读报表恢复凭证的交接与登记不一致")


def _binding_original(registry, instance):
    """按补绑事件复建历史身份，工作区迁移时另核对恢复凭证。"""
    directory = registry.directory(instance.deployment_id)
    event = read_json(directory / "strategy-binding.json")
    original = (directory / "strategy-binding.before.json").read_bytes()
    previous = Deployment.model_validate_json(original)
    if (
        hashlib.sha256(original).hexdigest() != event["before_sha256"]
        or event["deployment_id"] != instance.deployment_id
        or event["account_digest"] != instance.account_digest
        or event["from_strategy_id"] is not None
        or event["strategy_id"] != instance.strategy_id
        or previous.strategy_id is not None
    ):
        raise ValueError("策略补绑事件与登记身份不一致")
    bound = previous.model_copy(update={"strategy_id": instance.strategy_id})
    if bound != instance:
        _verify_receipt_move(registry, bound, instance, event["before_sha256"])
    return previous, bound, event


def validate_bound_observation(registry, instance, observed):
    """接受有完整证据的补绑前、后历史身份，保留旧观察代原文。"""
    try:
        original, bound, _ = _binding_original(registry, instance)
    except FileNotFoundError as exc:
        raise ValueError("部署登记与已发布观察身份不一致") from exc
    if Deployment.model_validate(observed) not in (original, bound):
        raise ValueError("已发布观察与补绑前登记不一致")


def bind_strategy(registry, deployment_id, strategy_id, account_digest, registration):
    """在登记锁内补绑只读报表观察，同一请求可重试且不会更换已有策略。"""
    from qrs.deployment.query.trading_status import published_status
    from qrs.strategy.definition.registry import strategy_descriptor

    with (
        exclusive_lock(registry.root / "registry.lock"),
        registry.control_lock(deployment_id),
    ):
        directory = registry.directory(deployment_id)
        current_path = directory / "deployment.json"
        raw = current_path.read_bytes()
        instance = Deployment.model_validate_json(raw)
        if instance.account_digest != account_digest:
            raise ValueError("账户摘要与部署登记不符")
        strategy_descriptor(strategy_id, registry.settings)
        if instance.strategy_id not in (None, strategy_id):
            raise ValueError("补绑只能填充空策略身份")
        published = published_status(registry.settings, deployment_id)
        if published["execution_view"].get("observation_source") != "statement":
            raise ValueError("补绑仅支持下单始终关闭的报表观察")
        if instance.metadata.get("observation_source") != "statement":
            raise ValueError("部署登记未声明只读报表来源")
        updated = instance.model_copy(update={"strategy_id": strategy_id})
        event_path = directory / "strategy-binding.json"
        if event_path.exists():
            previous, bound, event = _binding_original(registry, updated)
            if instance not in (previous, updated):
                raise ValueError("补绑期间登记发生变化")
        else:
            if instance.strategy_id is not None:
                raise ValueError("已有策略身份缺少本次补绑事件")
            _backup(directory / "strategy-binding.before.json", raw)
            previous = instance
            bound = updated
            event = {
                "kind": "strategy_bound",
                "deployment_id": deployment_id,
                "from_strategy_id": None,
                "strategy_id": strategy_id,
                "account_digest": account_digest,
                "before_sha256": hashlib.sha256(raw).hexdigest(),
                "recorded_at": utc_now(),
            }
        validate_instance = Deployment.model_validate(published["instance"])
        if validate_instance not in (previous, bound, updated):
            raise ValueError("已发布观察与待补绑登记不一致")
        mirror = None
        if registration is not None:
            registration = registration.resolve()
            root = registry.settings.workspace_root
            if root is None or not registration.is_relative_to(root.resolve()):
                raise ValueError("同步登记必须位于目标工作区内")
            mirror = read_yaml(registration)
            if Deployment.model_validate(mirror) not in (previous, updated):
                raise ValueError("工作区登记与补绑身份不一致")
            backup = directory / "strategy-binding.registration.yaml"
            if not backup.exists():
                _backup(backup, registration.read_bytes())
            elif Deployment.model_validate(read_yaml(backup)) != previous:
                raise ValueError("工作区登记备份与原身份不一致")
        if not event_path.exists():
            atomic_json(event_path, event)
        if instance != updated:
            atomic_json(current_path, updated.model_dump(mode="json"))
        if mirror is not None and mirror.get("strategy_id") != strategy_id:
            mirror["strategy_id"] = strategy_id
            write_yaml(registration, mirror)
        return {
            "deployment_id": deployment_id,
            "strategy_id": strategy_id,
            "event": "strategy_bound",
            "recorded_at": event["recorded_at"],
        }
