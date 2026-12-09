"""通过Python包入口点登记扩展命令，公共CLI不枚举私有策略。"""

from collections.abc import Mapping
from importlib.metadata import entry_points

import typer


def register_plugins(namespaces: Mapping[str, typer.Typer]) -> None:
    """按唯一名称加载已安装扩展，装载失败直接暴露。"""
    plugins = sorted(entry_points(group="qrs.cli"), key=lambda item: item.name)
    names = [item.name for item in plugins]
    if len(names) != len(set(names)):
        raise ValueError("CLI扩展入口名称重复")
    for plugin in plugins:
        plugin.load()(namespaces)
