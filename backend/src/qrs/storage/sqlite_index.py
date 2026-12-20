"""管理共享 SQLite 索引的连接、事务及基础读取。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from qrs.config import Settings


class SQLiteIndex:
    """各领域在同一数据库上建立自己的可重建索引。"""

    def __init__(self, settings: Settings) -> None:
        """绑定工作区的数据库位置。"""
        self.settings = settings

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """创建启用外键和字典行的短连接。"""
        connection = sqlite3.connect(self.settings.registry_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _rows(
        self, sql: str, parameters: tuple[object, ...] = ()
    ) -> list[dict[str, Any]]:
        """执行只读查询并转成普通字典。"""
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(sql, parameters).fetchall()]


def readonly_rows(path: Path, query: str, parameters=()) -> list[dict]:
    """仅打开已存在数据库，连接立即关闭，不初始化表或修复索引。"""
    if not path.exists():
        return []
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    ) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(query, parameters)]
