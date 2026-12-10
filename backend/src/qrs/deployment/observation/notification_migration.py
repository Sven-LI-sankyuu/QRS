"""显式归档旧部署通知来源与事故状态，保留原件并建立新的历史分界。"""

import hashlib
from pathlib import Path


def migrate_sources(settings, backup: Path, at) -> dict:
    """原样归档旧消费与事故状态；新边界不补发历史，未入箱事件必须先核对。"""
    import shutil

    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.io import read_json
    from qrs.storage.atomic import atomic_json

    if backup.exists():
        raise ValueError("来源迁移备份目标已经存在")
    registry = Deployments(settings)
    from .notification_activation import activation_boundary

    activation_boundary(settings, at, True)
    files = []
    for instance in registry.all():
        root = settings.storage_root / "health_probes"
        for path in (
            root / f"{instance.deployment_id}.json",
            root / f"producer-{instance.deployment_id}.json",
        ):
            if path.is_file():
                old = read_json(path)
                if old.get("pending"):
                    raise ValueError("旧状态仍有未入箱事件，先核对原文")
                files.append(path)
    backup.mkdir(parents=True)
    digests = {}
    for path in files:
        target = backup / path.name
        shutil.copyfile(path, target)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise ValueError("来源状态备份摘要不符")
        digests[path.name] = digest
    for instance in registry.all():
        root = settings.storage_root / "health_probes"
        path = root / f"{instance.deployment_id}.json"
        old = read_json(path) if path.is_file() else {}
        families = {}
        for issue in old.get("issues", []):
            family = f"{issue['source']}:{issue['code']}:L2"
            state = old.get("state", "healthy")
            if state not in {"healthy", "suspecting", "open", "flapping", "recovering"}:
                state = "healthy"
            families[family] = {**old, "state": state, "pending": [], "issues": [issue]}
        atomic_json(
            path,
            dict(
                schema_version=2,
                families=families,
                pending=[],
                state="healthy",
                updated_at=at.isoformat(),
                migration=str(backup),
            ),
        )
        atomic_json(
            root / f"producer-{instance.deployment_id}.json",
            dict(
                schema_version=2,
                activation_at=at.isoformat(),
                cursor=0,
                statements=[],
                periods={},
                pending=[],
                state="initializing",
                updated_at=at.isoformat(),
                migration=str(backup),
            ),
        )
    atomic_json(
        backup / "manifest.json",
        dict(activation_at=at.isoformat(), files=digests, replay_history=False),
    )
    return dict(
        deployments=len(registry.all()),
        files=len(files),
        activation_at=at.isoformat(),
        backup=str(backup),
    )
