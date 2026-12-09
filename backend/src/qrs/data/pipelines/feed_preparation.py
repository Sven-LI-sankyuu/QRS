"""执行配置显式登记的部署盘前准备命令，调度器只管理一次运行及其发布事实。"""

import subprocess
import sys
from typing import Any

from qrs.config import Settings
from qrs.data.assets.feed_references import latest_feed
from qrs.data.assets.index import DataIndex


def prepare_feed(
    settings: Settings, pipeline: dict[str, Any], target: str, config: dict[str, Any]
) -> dict[str, Any]:
    """验证声明的已审计依赖，完成一次准备后核对真实标准源版本。"""
    registry = DataIndex(settings)
    for dependency in config.get("dependencies", []):
        row = latest_feed(registry, dependency)
        if row["end_exclusive"] <= target:
            raise ValueError(
                f"FEED_DEPENDENCY_NOT_READY：盘前依赖尚未更新：{dependency}"
            )
    root = str(settings.backend_root.parent)
    command = [
        item.replace("{root}", root)
        .replace("{python}", sys.executable)
        .replace("{target}", target)
        for item in config["prepare_command"]
    ]
    result = subprocess.run(
        command, cwd=root, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    print(result.stdout, end="", flush=True)
    if result.returncode:
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        reason = lines[-1] if lines else "准备进程未输出具体原因"
        raise RuntimeError(f"盘前准备退出 {result.returncode}：{reason}")
    row = latest_feed(registry, pipeline["pipeline_id"])
    if row["end_exclusive"] <= target:
        raise ValueError("准备命令结束后未产生覆盖目标日的已审计标准源")
    return {"feed_id": pipeline["pipeline_id"], "feed_revision": row["revision"]}
