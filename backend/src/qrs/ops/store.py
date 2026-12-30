"""原子保存进程当前状态和变化记录；查询使用只读连接，不初始化业务数据。"""

import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .contracts import ServiceRuntimeRow


class OpsStore:
    """保存当前投影和按提交顺序排列的状态变化。"""

    def __init__(self, path: Path) -> None:
        """显式启动管家时建立运行数据库。"""
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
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

            connection.execute("""CREATE TABLE IF NOT EXISTS ops_changes (
                seq INTEGER PRIMARY KEY, service_id TEXT NOT NULL, fact TEXT NOT
                  NULL)""")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS service_changes ON "
                "ops_changes(service_id,seq)"
            )
            # 旧库已有服务必须先找到原事故文件。新服务才允许从第一条变化开始。
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='ops_incident_origins'"
            ).fetchone():
                connection.execute(
                    "CREATE TABLE ops_incident_origins(service_id TEXT PRIMARY KEY)"
                )
                connection.execute(
                    "INSERT INTO ops_incident_origins "
                    "SELECT DISTINCT service_id FROM ops_changes"
                )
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
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT desired_state,actual_state FROM ops_services "
                "WHERE service_id=?",
                (row.service_id,),
            ).fetchone()
            if previous != (row.desired_state, row.actual_state):
                connection.execute(
                    "INSERT INTO ops_changes(service_id,fact) VALUES (?,?)",
                    (row.service_id, json.dumps(values)),
                )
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
