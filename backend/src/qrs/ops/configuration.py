"""解析现行运维清单和工作区路径，供命令及部署巡检共用。"""

import logging
import sys
from pathlib import Path
from typing import Any

from qrs.config import get_settings
from qrs.io import read_yaml
from qrs.ops.contracts import ServiceSpec


def load_config(path: Path, *, settings=None) -> tuple[list[ServiceSpec], Path, Path]:
    """只展开清单声明的工作区占位符，命令保持参数数组。"""
    config = read_yaml(path)
    if set(config) - {
        "root",
        "database",
        "runtime",
        "services",
        "deployment_manifests",
    }:
        raise ValueError("进程清单包含未声明字段")
    root = (path.resolve().parent / config["root"]).resolve()

    settings = settings or get_settings(read_only=True)
    runtime_root = settings.runtime_root

    def expand(value: Any) -> Any:
        """递归展开两个固定路径，不执行 shell 或环境表达式。"""
        if isinstance(value, str):
            return (
                value.replace("{runtime}", str(runtime_root))
                .replace("{root}", str(root))
                .replace("{storage}", str(settings.storage_root))
                .replace("{workspace}", str(settings.workspace_root or root))
                .replace("{python}", sys.executable)
            )
        if isinstance(value, list):
            return [expand(item) for item in value]
        if isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        return value

    specs = [ServiceSpec.model_validate(expand(item)) for item in config["services"]]
    from qrs.data.transport.proxy_registry import managed_proxy_services

    paths = [
        (path.parent / expand(item)).resolve()
        for item in config.get("deployment_manifests", [])
    ]
    if paths:
        from qrs.deployment.definition.manifest import manifest_services

        specs.extend(manifest_services(paths, settings))
    specs.extend(managed_proxy_services(settings))
    from qrs.notifications.settings import load_settings

    try:
        needs_sender = load_settings(settings.config_root / "notifications").enabled
    except Exception as exc:
        logging.getLogger(__name__).error(
            "通知配置无效，将由独立发送服务报告：%s", type(exc).__name__
        )
        needs_sender = True
    from qrs.ops.store import OpsStore

    retained_sender = any(
        row["service_id"] == "notification_sender"
        for row in OpsStore.read(Path(expand(config["database"])))
    )
    if (needs_sender or retained_sender) and not any(
        ["notifications", "serve"] == spec.command[-2:] for spec in specs
    ):
        specs.append(
            ServiceSpec(
                service_id="notification_sender",
                display_name="通知发送服务",
                tier="infra",
                command=[sys.executable, "-m", "qrs.cli.app", "notifications", "serve"],
                cwd=str(root),
                healthcheck={"type": "process"},
            )
        )
    if sum(["notifications", "serve"] == spec.command[-2:] for spec in specs) > 1:
        raise ValueError("一份工作区发件箱只能配置一个通知发送服务")
    verify_maintenance(specs)
    if len({spec.service_id for spec in specs}) != len(specs):
        raise ValueError("可选服务与现有服务标识冲突")
    ports = set()
    from urllib.parse import urlsplit

    for spec in specs:
        check = spec.healthcheck
        if check.type in {"http", "tcp", "bridge_http"}:
            endpoint = urlsplit(("//" if check.type == "tcp" else "") + check.target)
            if endpoint.hostname in {"localhost", "127.0.0.1", "::1"}:
                port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
                if port in ports:
                    raise ValueError("本机服务监听端口冲突")
                ports.add(port)
    return specs, Path(expand(config["database"])), Path(expand(config["runtime"]))


def require_paths(spec):
    """执行前只校验本服务的本地依赖，禁止遗漏环境文件时继承默认环境。"""
    if not Path(spec.cwd).is_dir():
        raise ValueError(f"服务工作目录不存在：{spec.service_id}")
    if spec.env_file and not Path(spec.env_file).is_file():
        raise ValueError(f"服务环境文件不存在：{spec.service_id}")
    if spec.resumes_account:
        import json

        spec.require_account_command()
        path = Path(spec.command[5]) / "release.json"
        if not path.is_file():
            raise ValueError("缺少原账户发布")
        targets = json.loads(path.read_bytes())["resources"]
        owner = Path(targets["registration"])
        if (
            owner.stem != spec.healthcheck.target
            or not owner.is_file()
            or not Path(targets["ledger"]).is_file()
        ):
            raise ValueError("账户探针、登记或原库缺失")


def verify_maintenance(specs):
    """按实际入口拒绝重复维护职责，工作区自定义程序仍须取得资源锁。"""
    owners = {}
    for spec in specs:
        cmd = spec.command
        duties = []
        if "qrs.ops.maintenance" in cmd:
            duties.append("观察")
            if "--observations-only" not in cmd:
                duties.extend(["数据", "巡检"])
        if "maintain-all" in cmd and "data" in cmd:
            duties.append("数据")
            if "--data-only" not in cmd:
                duties.append("观察")
        if cmd[-2:] == ["notifications", "sources"]:
            duties.append("巡检")
        for role in duties:
            if role in owners:
                raise ValueError(f"{role}职责重复：{owners[role]}、{spec.service_id}")
            owners[role] = spec.service_id
    return owners
