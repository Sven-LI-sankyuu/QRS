"""从原工作区只读盘点恢复条件。管家持锁后用同一判断接管，显式复位另走控制口。"""

import fcntl
import os
import shutil
import socket
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from qrs.io import read_json, sha256_file

from .configuration import load_config, verify_maintenance
from .query import service_rows
from .store import OpsStore


def held(path):
    """只检验已存在的锁，不创建文件，也不以文件存在判定归属。"""
    try:
        with path.open("r") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def inventory(settings):
    """拒绝空模板、意外重定向的存储及没有原登记的清单。"""
    workspace = settings.workspace_root
    if not workspace or not settings.registry_path.is_file():
        raise ValueError("未找到原工作区登记库")
    mapping = workspace / ".qrs/paths.json"
    paths = read_json(mapping) if mapping.is_file() else {}
    if (
        Path(paths.get("storage", workspace / "storage")).resolve()
        != settings.storage_root.resolve()
    ):
        raise ValueError("当前存储与工作区映射不符")
    with closing(
        sqlite3.connect(settings.registry_path.as_uri() + "?mode=ro", uri=True)
    ) as db:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not any(
            name in tables and db.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone()
            for name in (
                "experiments",
                "feed_revisions",
                "datasets",
                "factor_instances",
                "runs",
            )
        ):
            raise ValueError("登记库没有可核实的原业务记录")
    specs, database, runtime = load_config(
        settings.config_root / "ops/services.yaml", settings=settings
    )
    if (
        database.resolve() != settings.storage_root / "ops.db"
        or runtime.resolve() != settings.runtime_root.resolve()
    ):
        raise ValueError("清单运行目录或业务库不属于当前工作区")
    if not {s.service_id for s in specs}.intersection(
        row["service_id"] for row in OpsStore.read(database)
    ):
        raise ValueError("缺少原受管服务登记")
    if len(os.fsencode(runtime / "ops.sock")) >= 108:
        raise ValueError("控制口路径过长，请指定当前容器的短运行目录")
    return specs, database, runtime


def dependencies(spec, settings):
    """核对命令、冻结目录、环境和本机端口，不向网关发请求。"""
    from .configuration import require_paths

    require_paths(spec)
    env = {}
    if spec.env_file:
        env = dotenv_values(spec.env_file, interpolate=False)
    args = spec.command.copy()
    if args[0] == "/usr/bin/env":
        args.pop(0)
        while args and "=" in args[0]:
            key, _, value = args.pop(0).partition("=")
            env[key] = value
    if not args or not shutil.which(args[0], path=env.get("PATH")):
        raise ValueError("启动程序不可执行")
    for key, path in (
        ("QRS_WORKSPACE", settings.workspace_root),
        ("QRS_STORAGE_ROOT", settings.storage_root),
        ("QRS_RUNTIME_ROOT", settings.runtime_root),
    ):
        if key in env and Path(env[key]).resolve() != path.resolve():
            raise ValueError("环境仍指向另一工作区或运行目录")
    for key in (
        "PYTHONPATH",
        "QRS_FRONTEND_DIST",
        "QRS_DOWNLOAD_LAUNCHER",
        "QRS_PUBLIC_AUTH_FILE",
    ):
        if key in env and not Path(env[key]).exists():
            raise ValueError(key + " 指向的文件或目录不存在")
    if env.get("QRS_DOWNLOAD_LAUNCHER") and not os.access(
        env["QRS_DOWNLOAD_LAUNCHER"], os.X_OK
    ):
        raise ValueError("下载启动器不可执行")
    for arg in args[1:]:
        if arg.startswith("/") and not Path(arg).exists():
            raise ValueError("命令引用的文件或目录缺失")
    if env.get("PYTHONPATH"):
        root = Path(env["PYTHONPATH"]).parent.parent
        receipt = root / "receipt.json"
        if root.is_relative_to(settings.runtime_root) and not receipt.is_file():
            raise ValueError("缺少原发布回执")
        if receipt.exists():
            record = read_json(receipt)
            hashes = record.get("source_hashes") or record["files"]
            if not hashes or any(
                sha256_file(root / name) != digest for name, digest in hashes.items()
            ):
                raise ValueError("发布文件与回执不符")
    check = spec.healthcheck
    if check.type in {"http", "bridge_http", "tcp"}:
        url = urlsplit(("//" if check.type == "tcp" else "") + check.target)
        if url.hostname in {"127.0.0.1", "localhost", "::1"}:
            with socket.socket(
                socket.AF_INET6 if url.hostname == "::1" else socket.AF_INET
            ) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(
                    (url.hostname, url.port or (443 if url.scheme == "https" else 80))
                )


def _origin(web):
    """只对已核实归属的本机只读入口检查匿名访问及写入拒绝。"""
    import json

    from .web_check import _get

    env = dotenv_values(web.env_file, interpolate=False)
    port = int(
        env.get("QRS_PUBLIC_FRONTEND_PORT")
        or os.getenv("QRS_PUBLIC_FRONTEND_PORT", "16889")
    )
    config = json.loads(_get(port, "/api/runtime-config"))
    if config["allow_writes"] or config["access_mode"] != "public_readonly":
        raise ValueError("源站权限异常")
    _get(port, "/login")
    _get(port, "/api/overview", 401)
    _get(port, "/api/preferences", 403, "POST")


def _broker_dependencies(settings, spec, specs, rows):
    """按连接档案核对网关独占权，观察仅在对应网关已接管并监听后启动。"""
    from qrs.brokers.adapters.ibkr.connection_profiles import ConnectionProfiles

    profiles = ConnectionProfiles(settings.storage_root / "trading_connections")
    if spec.observation_release:
        from qrs.deployment.definition.deployment_registry import Deployments

        instance = Deployments(settings).get(spec.deployment_id)
        if not instance.connection_profile_id:
            return
        from .contracts import HealthCheckSpec
        from .query import _listener_available

        profile = profiles.get(instance.connection_profile_id)
        if held(
            settings.storage_root
            / "deployment_views"
            / spec.deployment_id
            / "observer.lock"
        ):
            raise ValueError("另有观察进程持锁")
        host = "[::1]" if profile.host == "::1" else profile.host
        check = HealthCheckSpec(type="tcp", target=f"{host}:{profile.port}")
        for service in specs:
            if "--profile" not in service.command or not any(
                Path(arg).name == "start-ibkr-gateway.sh" for arg in service.command
            ):
                continue
            key = service.command[service.command.index("--profile") + 1]
            if key != instance.connection_profile_id:
                continue
            owner = rows.get(service.service_id, {})
            if owner.get("actual_state") != "running":
                raise ValueError("等待网关接管")
            if not _listener_available(check, owner["pid"]):
                raise ValueError("等待对应网关取得监听端口")
            return
        raise ValueError("须先核实外部网关归属")
    if "--profile" not in spec.command:
        raise ValueError("网关缺少登记档案")
    profile = profiles.get(spec.command[spec.command.index("--profile") + 1])
    root = settings.runtime_root / "ibkr"
    if not os.access(root / "gateway/ibgateway", os.X_OK):
        raise ValueError("网关程序不可执行")
    directory = root / "profiles" / profile.gateway_id
    if directory.exists():
        root = directory
    if held(root / "gateway.lock"):
        raise ValueError("原网关仍持锁")
    with socket.socket(
        socket.AF_INET6 if profile.host == "::1" else socket.AF_INET
    ) as sock:
        sock.bind((profile.host, profile.port))


def plan(
    settings,
    specs,
    database,
    allowed,
    *,
    only=(),
    active=(),
    disarmed=False,
    apply=False,
):
    """逐项保存最后成功时间和阻塞原因。只有明确核验授权和交接才接续敏感服务。"""
    from qrs.cli.ops import launch_specs

    by_id = {s.service_id: s for s in specs}
    if (set(only) | set(allowed)) - by_id.keys():
        raise ValueError("清单未声明所选服务")
    old = {r["service_id"]: r for r in OpsStore.read(database)}
    rows = {r["service_id"]: r for r in service_rows(old.values(), by_id)}
    owners = verify_maintenance(specs)
    locks = {
        "巡检": "health_probes/service.lock",
        "观察": "deployment_views/maintenance.lock",
        "数据": "data_ops/scheduler.lock",
    }
    result = {}
    for name, spec in by_id.items():
        row = old.get(name, {})
        entry = result[name] = dict(
            state="blocked", last_health_ok_at=row.get("last_health_ok_at")
        )
        if row.get("desired_state") == "stopped":
            entry.update(state="disabled", reason="原设置停用")
        elif rows.get(name, {}).get("actual_state") == "running":
            entry.update(state="healthy")
        elif only and name not in only:
            entry.update(state="excluded", reason="不在本次范围")
        elif row.get("actual_state") in {"crashed_locked", "circuit_open"}:
            entry.update(reason="保留原故障锁")
        elif name in active:
            if row.get("actual_state") == "running":
                entry.update(reason=rows[name]["last_error_summary"])
            else:
                entry.update(state="pending", reason="管家已接管，等待业务核实")
        elif row.get("pid") and Path("/proc", str(row["pid"])).exists():
            entry.update(reason="旧进程仍在或进程号已复用，须核实归属")
        elif (
            row.get("actual_state") == "starting"
            and not row.get("pid")
            and name not in allowed
        ):
            entry.update(reason="上次启动中断，子进程归属待核实")
        elif row.get("next_restart_at") and datetime.fromisoformat(
            row["next_restart_at"]
        ) > datetime.now(UTC):
            entry.update(reason="尚在退避期")
        else:
            try:
                if any(
                    arg in spec.command
                    for arg in ("run-release", "run-broker", "--confirm")
                ) or (spec.deployment_id and not spec.observation_release):
                    raise ValueError("恢复入口禁止启动交易")
                if spec.resumes_account:
                    from .configuration import require_paths
                    from .query import launch_digest

                    if row.get("desired_state") != "running" or row.get(
                        "launch_digest"
                    ) != launch_digest(spec):
                        raise ValueError("账户缺少同一发布的既有运行授权")
                    require_paths(spec)
                elif spec.tier == "trading_stateful":
                    if not spec.observation_release and "start-ibkr-gateway.sh" not in {
                        Path(arg).name for arg in spec.command
                    }:
                        raise ValueError("仅接续已核验网关和冻结观察")
                    launch_specs(settings, [spec], name)
                    if not disarmed or name not in allowed:
                        raise ValueError("待核实原会话交接、授权和停单")
                    _broker_dependencies(settings, spec, specs, rows)
                if (
                    name == "notification_sender"
                    or "notifications" in spec.command
                    and "serve" in spec.command
                ):
                    from qrs.notifications.settings import load_settings

                    if not load_settings(
                        settings.config_root / "notifications"
                    ).enabled:
                        entry.update(state="disabled", reason="通知已关闭")
                        continue
                    if name not in allowed:
                        raise ValueError("缺少外发授权")
                    if held(settings.storage_root / "notification-worker.lock") or held(
                        settings.runtime_root / "services/notification-worker.lock"
                    ):
                        raise ValueError("另有发送者持锁")
                if name == "public_tunnel" or "tunnel" in spec.command:
                    if (
                        name not in allowed
                        or rows.get("web_frontend", {}).get("actual_state") != "running"
                    ):
                        raise ValueError("等待原隧道授权和已核实的网页源站")
                    if "--token-file" in spec.command:
                        token = Path(
                            spec.command[spec.command.index("--token-file") + 1]
                        )
                        if (
                            not token.is_file()
                            or not token.stat().st_size
                            or token.stat().st_mode & 0o077
                        ):
                            raise ValueError("隧道凭据缺失或权限异常")
                    if apply:
                        _origin(by_id["web_frontend"])
                if (
                    name == "web_frontend"
                    and rows.get("web_api", {}).get("actual_state") != "running"
                ):
                    raise ValueError("等待网页接口探针")
                if any(
                    held(settings.storage_root / locks[role])
                    for role, owner in owners.items()
                    if owner == name
                ):
                    raise ValueError("已有业务进程持锁")
                dependencies(spec, settings)
                if name == "web_frontend" and apply:
                    from .web_check import check_web_release

                    check_web_release(specs, name)
                entry.update(state="ready")
            except Exception as error:
                entry.update(
                    reason=str(error)
                    if type(error) is ValueError
                    else type(error).__name__
                )
    return result


async def supervisor_owner(database, runtime):
    """交叉核实应答、进程启动身份及私有和持久锁；旧版管家只读展示。"""
    import asyncio

    from .client import request_control
    from .query import process_identity

    local = runtime / "ops-supervisor.lock"
    persistent = database.with_suffix(".supervisor.lock")
    if not held(local):
        if held(persistent):
            return "remote", None
        if any(
            process_identity(row.get("supervisor_pid"))
            == row.get("supervisor_instance")
            and row.get("supervisor_instance")
            for row in OpsStore.read(database)
        ):
            return "unverified", None
        return "absent", None
    try:
        response = await asyncio.wait_for(
            request_control(runtime, {"action": "ping"}), 2
        )
        pid = response.get("pid")
        instance = response.get("instance")
        if (
            not pid
            or not instance
            or process_identity(pid) != instance
            or response.get("database") != str(database)
        ):
            return "unverified", None
        locks = set()
        for fd in Path("/proc", str(pid), "fd").iterdir():
            try:
                if (
                    fd.resolve() in {local, persistent}
                    and "FLOCK" in (fd.parent.parent / "fdinfo" / fd.name).read_text()
                ):
                    locks.add(fd.resolve())
            except FileNotFoundError:
                continue
        if locks == {local, persistent}:
            return "verified", instance
    except (OSError, ValueError, TypeError):
        pass
    return "unverified", None


async def recover_services(settings, only, allowed, disarmed, apply):
    """保留动作前的巡检水位；有限等待依赖的真实成功探针，不复位失败项。"""
    import asyncio

    from qrs.notifications.query.status import pipeline_status

    from .client import request_control

    specs, database, runtime = inventory(settings)

    def evidence():
        """区分最后一次完成、最后成功、积压及各级受理状态。"""
        status = pipeline_status(settings)
        source = status["source"]
        sender = status["sender"]
        checks = {
            name: {
                key: value.get(key)
                for key in ("state", "updated_at", "last_success_at")
            }
            for name, value in {
                **source["checks"],
                "producers": source,
                "sender": sender,
            }.items()
        }
        checks["sender"].update(
            overdue_count=sender.get("overdue_count"),
            outbox_error=sender.get("outbox_error"),
            channels={
                name: {
                    k: row.get(k)
                    for k in ("accepted_tiers", "unverified_levels", "unverified_tiers")
                }
                for name, row in sender.get("channels", {}).items()
            },
        )
        return checks

    before = evidence()
    owner, instance = await supervisor_owner(database, runtime)
    choices = plan(settings, specs, database, allowed, only=only, disarmed=disarmed)
    report = dict(supervisor=owner, before=before, services=choices)
    if apply and instance:
        request = dict(
            action="recover",
            instance=instance,
            only=only,
            allowed=allowed,
            disarmed=disarmed,
        )
        deadline = (
            asyncio.get_running_loop().time()
            + sum(
                s.healthcheck.startup_seconds
                for s in specs
                if s.service_id in {"web_api", "web_frontend"}
                or "--profile" in s.command
            )
            + 10
        )
        while True:
            choices = (await request_control(runtime, request))["services"]
            report["services"] = choices
            pending = {k for k, v in choices.items() if v["state"] == "pending"}
            waiting_gateway = any(
                v.get("reason") == "等待对应网关取得监听端口" for v in choices.values()
            )
            if (
                not pending and not waiting_gateway
            ) or asyncio.get_running_loop().time() > deadline:
                break
            for _ in range(20):
                await asyncio.sleep(0.25)
                rows = service_rows(
                    OpsStore.read(database), {s.service_id: s for s in specs}
                )
                if any(
                    row["service_id"] in pending
                    and row["actual_state"]
                    in {"running", "crashed_locked", "circuit_open"}
                    for row in rows
                ):
                    break
    elif owner not in {"verified", "absent"} or apply:
        for row in choices.values():
            if row["state"] == "ready":
                row.update(state="blocked", reason="唯一管家尚未核实")
    if apply:
        report["after"] = evidence()
    report["partial"] = (
        owner not in {"verified", "absent"}
        or (apply and not instance)
        or any(v["state"] in {"blocked", "pending"} for v in choices.values())
    )
    report["checked_at"] = datetime.now(UTC).isoformat()
    return report
