"""只读单表投影进程状态与首页提醒，不初始化或控制任何服务。"""

from typing import Any

from qrs.config import Settings
from qrs.io import read_yaml_cached
from qrs.ops.store import OpsStore


def ops_status(settings: Settings) -> list[dict[str, Any]]:
    """单次只读 SQLite 查询返回已提交的运行状态。"""
    rows = OpsStore.read(settings.storage_root / "ops.db")
    if not rows:
        return []
    config = read_yaml_cached(settings.config_root / "ops/services.yaml")
    identities = {row["service_id"] for row in config["services"]}
    return [row for row in rows if row["service_id"] in identities]


def ops_alerts(settings: Settings) -> list[dict[str, str]]:
    """基础设施停止或熔断、有状态进程锁定进入既有提醒带。"""
    alerts = []
    for row in ops_status(settings):
        state = row["actual_state"]
        if row["desired_state"] == "stopped":
            continue
        if state == "crashed_locked" or (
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
                    }[state],
                    "target_path": "/",
                }
            )
    return alerts
