"""以目录定义和已登记版本标识查询缓存，避免使用每次重建的对象地址。"""

from qrs.config import Settings
from qrs.factor.definition.registry import FACTORS
from qrs.io import file_identity
from qrs.storage.workspace_sources import records
from qrs.strategy.definition.registry import list_strategies


def catalog_identity(settings: Settings) -> tuple:
    """包含两类完整定义；登记、更新和撤下任一项都改变身份。"""
    return (
        tuple(item.model_dump_json() for item in list_strategies(settings)),
        tuple(
            registration.definition.model_dump_json()
            for _, registration in sorted(FACTORS.items())
        ),
        tuple(
            (name, row["snapshot"])
            for name, row in sorted(records(settings, "qrs.factor_plugins").items())
        ),
    )


def registry_identity(settings: Settings) -> tuple:
    """同时检查数据库及预写日志，写入尚未合并时也能立即失效。"""
    path = settings.registry_path
    return tuple(
        file_identity(item) if item.exists() else None
        for item in (path, path.with_name(path.name + "-wal"))
    )
