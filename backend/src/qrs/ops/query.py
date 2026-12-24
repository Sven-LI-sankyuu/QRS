"""只读单表投影进程状态与首页提醒，不初始化或控制任何服务。"""

from typing import Any

from qrs.config import Settings
from qrs.io import read_yaml_cached
from qrs.ops.store import OpsStore


def process_identity(pid, *, parent=None):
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
        digest.update((root / "cmdline").read_bytes())
        return digest.hexdigest()
    except (OSError, IndexError, ValueError):
        return None


def launch_digest(spec):
    """保留管家实际接管的清单摘要，清单变化后旧行不证明新版在跑。"""
    from hashlib import sha256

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
        if not owner or owner != row.get("supervisor_instance"):
            reason = "当前管家身份未核实"
        elif not child or child != row.get("process_instance"):
            reason = "服务进程已退出或身份改变"
        elif not specs[key] or launch_digest(specs[key]) != row.get("launch_digest"):
            reason = "运行配置与当前清单不符"
        elif (
            interval != specs[key].healthcheck.interval_seconds
            or not 0 <= age <= 3 * interval + 2
        ):
            reason = "服务探针缺少当前有效成功记录"
        elif not _listener_available(specs[key].healthcheck, row["pid"]):
            reason = "未核实受管服务监听本机端口"
        else:
            continue
        row.update(actual_state="unverified", last_error_summary=reason)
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
            reasons = [
                current["detail"],
                sender.get("message") if sender.get("state") == "unverified" else None,
            ]
            if sender.get("state") in (None, "stale", "failed", "stopped"):
                reasons.append("发送器心跳缺失、过期或已停止")
            if sender.get("overdue_count"):
                reasons.append(f"待发消息或发送租约超期 {sender['overdue_count']} 条")
            current.update(
                code="sender_unhealthy",
                title="通知发送服务",
                detail="，".join(filter(None, reasons)) or "通知发送异常",
            )
    return alerts
