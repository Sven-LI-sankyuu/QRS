"""只读单表投影进程状态与首页提醒，不初始化或控制任何服务。"""

from typing import Any

from qrs.config import Settings
from qrs.io import read_yaml_cached
from qrs.ops.store import OpsStore


def process_identity(pid, *, parent=None, observation=None, trading=None):
    """使用本次启动、进程命名空间、启动时钟和实际命令识别进程，不输出参数。"""
    from hashlib import sha256
    from pathlib import Path

    if not pid or pid <= 0:
        return None
    try:
        root = Path("/proc") / str(pid)
        stat = (root / "stat").read_text().rsplit(")", 1)[1].split()
        if stat[0] in {"X", "Z"} or (parent and int(stat[1]) != parent):
            return None
        digest = sha256(Path("/proc/sys/kernel/random/boot_id").read_bytes())
        digest.update(f"{pid}:{(root / 'ns/pid').stat().st_ino}:{stat[19]}".encode())
        command = (root / "cmdline").read_bytes()
        if not command:
            return None
        if observation:
            command = _observation_launcher(root, command, observation)
        elif trading:
            command = _trading_launcher(root, command, trading)
        digest.update(command)
        return digest.hexdigest()
    except (OSError, IndexError, ValueError):
        return None


def _observation_launcher(root, command, spec):
    """只在冻结观察命令、工作目录及解释器完全符合约定时还原同一进程的启动参数。"""
    import os
    from pathlib import Path

    args = spec.command
    marker = ["-m", "qrs.cli.app", "deployment", "observe-release"]
    if not spec.observation_release or args[-6:-2] != marker:
        return command
    directory = Path(args[-2])
    if (
        directory.name != spec.observation_release
        or (root / "cwd").resolve() != directory / "backend/src"
    ):
        return command
    actual = os.fsdecode(command).split("\0")
    if actual[1:] != [
        "-m",
        "qrs.cli.app",
        "deployment",
        "observe-broker",
        str(directory / "deployment.yaml"),
        "",
    ]:
        return command
    interpreter = Path(actual[0])
    if (
        len(args) < 7
        or interpreter.parent != Path(args[-7]).parent
        or not (interpreter.samefile(args[-7]) and interpreter.samefile(root / "exe"))
    ):
        return command
    return os.fsencode("\0".join([actual[0], *args[-6:], ""]))


def _trading_launcher(root, command, spec):
    """只对显式等待授权的固定发布，核对原地执行后的解释器、参数和运行目录。"""
    import os
    import re
    from pathlib import Path

    args = spec.command
    if (
        spec.tier != "trading_stateful"
        or not spec.deployment_id
        or spec.observation_release
        or len(args) < 10
        or args[-9:-5] != ["-m", "qrs.cli.app", "deployment", "run-release"]
        or args[-3:] != ["--confirm", "--continuous", "--wait-for-authorization"]
    ):
        return command
    folder, sha = args[-5:-3]
    directory = Path(folder)
    actual = os.fsdecode(command).split("\0")
    if (
        not directory.is_absolute()
        or directory.parent.name != "release_bundles"
        or directory.parent.parent.name != spec.deployment_id
        or not re.fullmatch("[0-9a-f]{64}", sha)
        or actual[1:]
        != [
            "-m",
            "qrs.deployment.runtime.events_loop",
            folder,
            sha,
            "--confirm",
            "--continuous",
            "",
        ]
    ):
        return command
    python = Path(actual[0])
    cwd = (root / "cwd").resolve()
    if (
        not python.is_absolute()
        or python.parent != Path(args[-10]).parent
        or not python.samefile(args[-10])
        or not python.samefile(root / "exe")
        or cwd.parts[-2:] != (spec.deployment_id, directory.name)
        or len(cwd.parts) < 5
        or cwd.parts[-4] != "vnpy"
    ):
        return command
    try:
        manifest = read_yaml_cached(directory / "deployment.yaml")
    except (OSError, ValueError):
        return command
    if (
        not isinstance(manifest, dict)
        or manifest.get("account_digest") != cwd.parts[-3]
        or manifest.get("release_id") != directory.name
        or manifest.get("deployment_id") != spec.deployment_id
    ):
        return command
    env = (root / "environ").read_bytes().split(b"\0")
    if any(
        os.fsencode(f"{key}={value}") not in env
        for key, value in {
            "QRS_RELEASE_ROOT": directory,
            "PYTHONPATH": directory / "backend/src",
            "QRS_RUNTIME_ROOT": cwd.parents[3],
        }.items()
    ):
        return command
    return os.fsencode("\0".join([actual[0], *args[-9:], ""]))


def launch_digest(spec):
    """保留管家实际接管的清单摘要，清单变化后旧行不证明新版在跑。"""
    from hashlib import sha256
    from pathlib import Path

    def canonical(command):
        """同一虚拟环境内的解释器别名统一为 python，保留环境路径。"""
        result = []
        for arg in command:
            path = Path(arg)
            if path.is_absolute() and path.name.startswith("python3"):
                base = path.with_name("python")
                if base.is_file() and path.is_file() and base.samefile(path):
                    arg = str(base)
            result.append(arg)
        return result

    spec = spec.model_copy(
        update={
            "command": canonical(spec.command),
            "restart_policy": spec.restart_policy.model_copy(
                update={"disarm_command": canonical(spec.restart_policy.disarm_command)}
            ),
        }
    )
    return sha256(spec.model_dump_json().encode()).hexdigest()


def _listener_available(check, pid):
    """被动核对本机监听端口，不给网关发连接。远程端点只使用管家最近的探针。"""
    from pathlib import Path
    from urllib.parse import urlsplit

    if check.type not in {"http", "tcp", "bridge_http"}:
        return True
    endpoint = urlsplit(("//" if check.type == "tcp" else "") + check.target)
    if endpoint.hostname not in {"127.0.0.1", "::1", "localhost"}:
        return True
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    owners = set()
    for path in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        try:
            for line in path.read_text().splitlines()[1:]:
                fields = line.split()
                if fields[3] != "0A" or int(fields[1].split(":")[-1], 16) != port:
                    continue
                address = fields[1].split(":")[0]
                if address not in {
                    "0100007F",
                    "00000000",
                    "00000000000000000000000001000000",
                    "00000000000000000000000000000000",
                    "0000000000000000FFFF00000100007F",
                }:
                    continue
                if (
                    endpoint.hostname == "127.0.0.1"
                    and address == "00000000000000000000000001000000"
                ):
                    continue
                if endpoint.hostname == "::1" and (
                    len(address) == 8 or "FFFF" in address
                ):
                    continue
                owners.add("socket:[" + fields[9] + "]")
        except (OSError, IndexError, ValueError):
            continue
    pending = [str(pid)]
    seen = set()
    while owners and pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        root = Path("/proc") / current
        try:
            for fd in (root / "fd").iterdir():
                try:
                    if str(fd.readlink()) in owners:
                        return True
                except OSError:
                    continue
            for task in (root / "task").iterdir():
                try:
                    pending.extend((task / "children").read_text().split())
                except OSError:
                    continue
        except OSError:
            continue
    return False


def service_rows(rows, specs, *, now=None):
    """仅在当前进程及最近成功探针均有证据时确认运行，保留原报告状态。"""
    from datetime import UTC, datetime

    now = now or datetime.now(UTC)
    result = []
    for original in rows:
        key = original["service_id"]
        if key not in specs:
            continue
        row = dict(original, reported_state=original["actual_state"])
        result.append(row)
        if row["actual_state"] != "running":
            continue
        supervisor = row.get("supervisor_pid")
        owner = process_identity(supervisor)
        child = process_identity(row.get("pid"), parent=supervisor)
        try:
            stamp = datetime.fromisoformat(row.get("last_health_ok_at"))
            age = (now - stamp).total_seconds()
            interval = float(row.get("probe_interval") or 0)
        except (ValueError, TypeError):
            age, interval = -1, 0
        reasons = []
        if not owner or owner != row.get("supervisor_instance"):
            reasons.append("supervisor")
        if not child or (
            child != row.get("process_instance")
            and not (
                specs[key]
                and specs[key].tier == "trading_stateful"
                and row.get("process_instance")
                and process_identity(
                    row["pid"],
                    parent=supervisor,
                    observation=specs[key] if specs[key].observation_release else None,
                    trading=None if specs[key].observation_release else specs[key],
                )
                == row["process_instance"]
            )
        ):
            reasons.append(
                "child" if "supervisor" not in reasons else "child_unverified"
            )
        if not specs[key] or launch_digest(specs[key]) != row.get("launch_digest"):
            reasons.append("configuration")
        elif (
            interval != specs[key].healthcheck.interval_seconds
            or not 0 <= age <= 3 * interval + 2
        ):
            reasons.append("probe")
        if specs[key] and not _listener_available(
            specs[key].healthcheck, row.get("pid")
        ):
            reasons.append("listener")
        if reasons:
            messages = {
                "supervisor": "当前管家身份未核实",
                "child": "服务进程已退出或身份改变",
                "child_unverified": "服务进程归属待核实",
                "configuration": "运行配置与当前清单不符",
                "probe": "服务探针缺少当前有效成功记录",
                "listener": "未核实受管服务监听本机端口",
            }
            row.update(
                actual_state="unverified",
                verification_errors=reasons,
                last_error_summary="，".join(messages[key] for key in reasons),
            )
    if "notification_sender" in specs and not any(
        r["service_id"] == "notification_sender" for r in result
    ):
        from dataclasses import asdict

        from .contracts import ServiceRuntimeRow

        result.append(
            asdict(
                ServiceRuntimeRow(
                    service_id="notification_sender",
                    tier="infra",
                    desired_state="running",
                    actual_state="unverified",
                    last_error_summary="清单要求通知发送器，管家尚未接管",
                )
            )
        )
    return result


def ops_status(settings: Settings) -> list[dict[str, Any]]:
    """只读查询，不创建状态表或启动任何进程。"""
    from .configuration import load_config

    path = settings.config_root / "ops/services.yaml"
    if not path.exists():
        return []
    config = read_yaml_cached(path)
    if "root" not in config:
        rows = OpsStore.read(settings.storage_root / "ops.db")
        return service_rows(
            rows, {item["service_id"]: None for item in config["services"]}
        )
    specs, database, _ = load_config(path, settings=settings)
    rows = OpsStore.read(database)
    return service_rows(rows, {s.service_id: s for s in specs})


def ops_alerts(settings: Settings) -> list[dict[str, str]]:
    """基础设施停止或熔断、有状态进程锁定进入既有提醒带。"""
    alerts = []
    for row in ops_status(settings):
        state = row["actual_state"]
        if row["desired_state"] == "stopped":
            continue
        if state in {"crashed_locked", "unverified"} or (
            row["tier"] == "infra" and state in {"circuit_open", "stopped"}
        ):
            alerts.append(
                {
                    "severity": "error" if state != "stopped" else "warning",
                    "source": "ops:" + row["service_id"],
                    "title": row["service_id"],
                    "detail": {
                        "crashed_locked": "异常退出，已锁定",
                        "circuit_open": "重启熔断",
                        "stopped": "服务已停止",
                        "unverified": row["last_error_summary"],
                    }[state],
                    "target_path": "/",
                }
            )
            instance = row.get("supervisor_instance")
            reasons = row.get("verification_errors", [])
            if (
                "supervisor" in reasons
                and not {"configuration", "listener", "child"}.intersection(reasons)
                and instance
                and row["tier"] == "infra"
            ):
                from hashlib import sha256

                alerts[-1]["cause_id"] = sha256(
                    f"{settings.storage_root}:{instance}".encode()
                ).hexdigest()[:24]
                if row.get("last_health_ok_at"):
                    alerts[-1]["last_probe_at"] = row["last_health_ok_at"]
    from qrs.notifications.query.status import pipeline_status

    sender_status = pipeline_status(settings)
    if sender_status.get("enabled"):
        sender = sender_status.get("sender") or {}
        current = next(
            (a for a in alerts if a["source"] == "ops:notification_sender"), None
        )
        if sender.get("state") != "healthy":
            if current is None:
                current = dict(
                    severity="warning",
                    source="ops:notification_sender",
                    title="通知发送服务",
                    target_path="/",
                    detail="",
                )
                alerts.append(current)
            current.pop("cause_id", None)
            reasons = [
                current["detail"],
                sender.get("message") if sender.get("state") == "unverified" else None,
            ]
            if sender.get("state") in (
                None,
                "missing",
                "unreadable",
                "stale",
                "failed",
                "stopped",
            ):
                reasons.append("发送器心跳缺失、过期或已停止")
            if sender.get("overdue_count"):
                reasons.append(f"待发消息或发送租约超期 {sender['overdue_count']} 条")
            current.update(
                code="sender_unhealthy",
                title="通知发送服务",
                detail="，".join(filter(None, reasons)) or "通知发送异常",
            )

        def issue(key, title, detail):
            """进程、业务进度和回执各自拥有独立身份。"""
            alerts.append(
                dict(
                    severity="warning",
                    source="notifications:" + key,
                    title=title,
                    detail=detail,
                    target_path="/",
                )
            )

        if sender.get("outbox_error"):
            issue("outbox", "通知发件箱", "队列和回执不可读")
        if sender_status.get("configuration_error"):
            issue(
                "configuration", "通知配置与存储", sender_status["configuration_error"]
            )
        source = sender_status.get("source") or {}
        if (
            source.get("state") != "healthy"
            or source.get("late_reports")
            or (source.get("extension") or {}).get("state") == "failed"
        ):
            issue(
                "producers",
                "账户报告",
                "有已到期的账户报告待核对"
                if source.get("late_reports")
                else "报告生产进度待核实",
            )
        if not source.get("activation_at"):
            issue("activation", "通知启用时间", "启用边界待核实")
        for name, check in source.get("checks", {}).items():
            if check["state"] not in {"healthy", "inactive"}:
                title = {
                    "data": "数据与看盘",
                    "platform": "共享服务巡检",
                    "service": "账户巡检",
                }[name]
                issue(
                    name,
                    title,
                    "巡检失败" if check["state"] == "failed" else "巡检进度待核实",
                )
        if sender_status.get("disposition_counts", {}).get("unmatched"):
            issue("routes", "通知路由", "存在未匹配渠道的事件")
        for channel, info in sender.get("channels", {}).items():
            for tier in info.get("unverified_tiers", {}):
                issue(
                    f"receipt:{channel}:{tier}",
                    "收件待核实",
                    f"{channel} · {tier} 收件待核实",
                )
    return alerts


def available(settings, role):
    """以清单实际职责核对进程与业务进度，站外只取得布尔结果。"""
    from qrs.notifications.query.status import pipeline_status

    from .configuration import load_config, verify_maintenance

    specs, db, _ = load_config(
        settings.config_root / "ops/services.yaml", settings=settings
    )
    rows = service_rows(OpsStore.read(db), {s.service_id: s for s in specs})
    live = {
        r["service_id"]
        for r in rows
        if r["actual_state"] == "running" and r["desired_state"] == "running"
    }
    status = pipeline_status(settings)
    if not status["enabled"]:
        return False
    if role == "sources":
        source = status["source"]
        return (
            verify_maintenance(specs).get("巡检") in live
            and bool(source["activation_at"])
            and all(
                value["state"] in {"healthy", "inactive", "failed"}
                and (value.get("updated_at") or value.get("disabled"))
                for value in [source, *source["checks"].values()]
            )
        )
    if role == "sender":
        sender = status["sender"]
        return (
            any(
                s.service_id in live and s.command[-2:] == ["notifications", "serve"]
                for s in specs
            )
            and sender["state"] == "healthy"
            and not sender.get("outbox_error")
            and not status["configuration_error"]
            and not status["disposition_counts"].get("unmatched")
            and not any(
                info.get("unverified_tiers") for info in sender["channels"].values()
            )
        )
    raise ValueError("未知监测职责")
