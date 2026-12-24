"""只在单表保存进程运行态；查询使用只读连接，不初始化业务数据。"""

import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .contracts import ServiceRuntimeRow


class OpsStore:
    """提供 WAL 单表的原子运行投影。"""

    def __init__(self, path: Path) -> None:
        """显式启动管家时建立运行数据库。"""
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            integers = {
                "pid",
                "supervisor_pid",
                "restart_count_window",
                "last_exit_code",
            }
            columns = ",".join(
                f"{name} {'INTEGER' if name in integers else 'TEXT'}"
                + (" PRIMARY KEY" if name == "service_id" else "")
                for name in ServiceRuntimeRow.__dataclass_fields__
            )
            connection.execute(f"CREATE TABLE IF NOT EXISTS ops_services ({columns})")

            present = {
                r[1] for r in connection.execute("PRAGMA table_info(ops_services)")
            }
            for name in ServiceRuntimeRow.__dataclass_fields__.keys() - present:
                kind = "INTEGER" if name in integers else "TEXT"
                connection.execute(f"ALTER TABLE ops_services ADD COLUMN {name} {kind}")

    def write(self, row: ServiceRuntimeRow) -> None:
        """单事务替换一行，读者只会看到完整投影。"""
        values = asdict(row)
        placeholders = ",".join("?" for _ in values)
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                f"INSERT OR REPLACE INTO ops_services ({','.join(values)}) "
                f"VALUES ({placeholders})",
                tuple(values.values()),
            )

    @staticmethod
    def read(path: Path) -> list[dict[str, Any]]:
        """缺少数据库表示尚未托管；已有数据库错误忠实抛出。"""
        if not path.exists():
            return []
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM ops_services ORDER BY service_id"
                )
            ]
