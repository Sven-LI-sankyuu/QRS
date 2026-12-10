"""发现用户显式安装的策略与因子插件，冻结执行使用独立入口清单。

插件是可执行 Python 代码，仅从安装元数据或服务端配置目录加载；请求参数不能指定源码。
"""

import importlib.metadata as metadata
import os
import sys
from functools import lru_cache
from pathlib import Path

GROUPS = (
    "qrs.strategy_plugins",
    "qrs.factor_plugins",
    "qrs.deployment_hooks",
    "qrs.backtest_engines",
    "qrs.broker_adapters",
    "qrs.mixed_data_contracts",
    "qrs.report_extensions",
)


@lru_cache(maxsize=8)
def _discover(paths: str, frozen: str) -> dict:
    """按配置身份缓存目录，重复入口和未知冻结格式直接拒绝。"""
    result = {group: {} for group in GROUPS}
    if frozen:
        from qrs.storage.plugin_snapshots import verify_plugin_snapshot

        manifest = verify_plugin_snapshot(Path(frozen))
        root = str(Path(frozen).parent / "src")
        sys.path.insert(0, root)
        for item in manifest["plugins"]:
            entry = metadata.EntryPoint(
                name=item["name"], value=item["entrypoint"], group=item["group"]
            )
            result[item["group"]][item["name"]] = entry
        return result
    directories = [
        str(Path(path).expanduser().resolve())
        for path in paths.split(os.pathsep)
        if path
    ]
    for directory in directories:
        if not Path(directory).is_dir():
            raise FileNotFoundError("QRS_PLUGIN_PATHS 目录不存在")
        if directory not in sys.path:
            sys.path.insert(0, directory)
    distributions = list(metadata.distributions())
    seen = set()
    for distribution in distributions:
        identity = (distribution.metadata["Name"], str(distribution.locate_file("")))
        if identity in seen:
            continue
        seen.add(identity)
        for entry in distribution.entry_points:
            if entry.group not in GROUPS:
                continue
            if entry.name in result[entry.group]:
                raise ValueError(f"插件入口重复: {entry.group}/{entry.name}")
            result[entry.group][entry.name] = entry
    return result


def frozen_plugin_manifest() -> Path | None:
    """实验进程和冻结发布共享同一快照位置，不回落到当前安装插件。"""
    frozen = os.environ.get("QRS_FROZEN_PLUGIN_SNAPSHOT", "")
    if not frozen:
        bundled = list(
            (Path(__file__).parent / "_frozen_plugins").glob("*/manifest.json")
        )
        if len(bundled) > 1:
            raise ValueError("发布包含多个插件快照")
        if bundled:
            frozen = str(bundled[0])
    return Path(frozen) if frozen else None


def plugin_entries(group: str) -> dict:
    """服务端配置决定插件集合，公开只读请求不会安装任何插件。"""
    if group not in GROUPS:
        raise ValueError("未知插件分组")
    frozen = frozen_plugin_manifest()
    if os.environ.get("QRS_RELEASE_ROOT") and frozen is None:
        return {}
    installed = _discover(
        os.environ.get("QRS_PLUGIN_PATHS", ""),
        str(frozen) if frozen else "",
    )[group]
    if frozen:
        return installed
    from qrs.config import get_settings
    from qrs.storage.workspace_sources import records

    settings = get_settings()
    result = dict(installed)
    for name, row in records(settings, group).items():
        if name in installed and row["plugin"].get("spec") is not None:
            raise ValueError(f"工作区入口与安装插件冲突：{name}")
        result[name] = RegisteredEntry(settings, row)
    return result


class RegisteredEntry:
    """受信执行动作从已登记快照加载指定入口。"""

    def __init__(self, settings, row):
        """保存快照引用，枚举入口时不读取或执行源码。"""
        self.settings = settings
        self.row = row
        self.name = row["plugin"]["name"]
        self.group = row["plugin"]["group"]

    def load(self):
        """核对快照后定位模块，避免将当前编辑目录加入导入路径。"""
        from qrs.storage.plugin_snapshots import verify_plugin_snapshot
        from qrs.storage.workspace_sources import snapshot_root

        root = snapshot_root(self.settings) / self.row["snapshot"]
        data = verify_plugin_snapshot(root / "manifest.json")
        item = next(
            i
            for i in data["plugins"]
            if (i["group"], i["name"]) == (self.group, self.name)
        )
        src = str(root / "src")
        if src not in sys.path:
            sys.path.insert(0, src)
        return metadata.EntryPoint(
            name=self.name, group=self.group, value=item["entrypoint"]
        ).load()


def load_plugin(group: str, name: str):
    """装载单项注册工厂，工厂返回值继续由领域注册表核验。"""
    return plugin_entries(group)[name].load()()
