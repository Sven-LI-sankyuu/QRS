"""持久化账户级停单开关；独立于 Run，跨发布和进程重启保持锁定。"""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from qrs.data.instruments.clock import SystemClock


class KillSwitchState(BaseModel):
    """首个触发原因持续保留，恢复必须记录人工操作者。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    state: Literal["armed", "halted"] = "armed"
    reason: str | None = None
    trigger_source: (
        Literal[
            "manual",
            "daily_loss_limit",
            "max_drawdown",
            "consecutive_rejects",
            "maintenance_margin",
        ]
        | None
    ) = None
    triggered_at: AwareDatetime | None = None
    resumed_at: AwareDatetime | None = None
    operator: str | None = None


class KillSwitchStore:
    """一个账户状态库只保存一把锁，同账户的部署共享锁定事实。"""

    def __init__(self, database: Path | str, *, clock=None):
        """仅增加独立状态表，不修改交易事实。"""
        self.clock = clock or SystemClock()
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database, timeout=30)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS deployment_kill_switches "
                "(scope TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS deployment_kill_switch_events "
                "(sequence INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)"
            )

    def status(self) -> KillSwitchState:
        """每次裁决重新读取，不缓存旧授权。"""
        with closing(sqlite3.connect(self.database, timeout=30)) as db:
            row = db.execute(
                "SELECT body FROM deployment_kill_switches WHERE scope='account'"
            ).fetchone()
        return KillSwitchState.model_validate_json(row[0]) if row else KillSwitchState()

    def halt(
        self, reason: str, trigger_source="manual", operator="system", *, explicit=False
    ) -> KillSwitchState:
        """原子锁定且保留首次触发证据，重复风控不会覆盖人工原因。"""
        if not reason.strip() or not operator.strip():
            raise ValueError("停单原因和操作者必须非空")
        with closing(sqlite3.connect(self.database, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT body FROM deployment_kill_switches WHERE scope='account'"
            ).fetchone()
            previous = (
                KillSwitchState.model_validate_json(row[0])
                if row
                else KillSwitchState()
            )
            if previous.state == "halted" and not (
                previous.reason == "strategy_session_stopping"
                and (explicit or trigger_source != "manual")
            ):
                return previous
            state = KillSwitchState(
                state="halted",
                reason=reason,
                trigger_source=trigger_source,
                triggered_at=self.clock.now(),
                resumed_at=previous.resumed_at,
                operator=operator,
            )
            if previous.state == "halted":
                # 保留首次原因。另记收盘后新增的人工或风控否决，防止接续误解锁。
                db.execute(
                    "INSERT INTO deployment_kill_switch_events(body) VALUES (?)",
                    (state.model_dump_json(),),
                )
                return previous
            self._save(db, state)
            return state

    def resume(
        self,
        *,
        confirm: bool,
        operator: str,
        guard: Callable[[sqlite3.Connection, KillSwitchState], None] | None = None,
    ) -> KillSwitchState:
        """显式确认只清账户停单锁，不授予运行器 ARM 权限。"""
        if confirm is not True or not operator.strip():
            raise ValueError("恢复需要 --confirm 和明确操作者")
        with closing(sqlite3.connect(self.database, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT body FROM deployment_kill_switches WHERE scope='account'"
            ).fetchone()
            previous = (
                KillSwitchState.model_validate_json(row[0])
                if row
                else KillSwitchState()
            )
            if guard is not None:
                guard(db, previous)
            state = previous.model_copy(
                update={
                    "state": "armed",
                    "resumed_at": self.clock.now(),
                    "operator": operator,
                }
            )
            self._save(db, state)
            return state

    @staticmethod
    def _save(db, state):
        """当前状态和控制审计在同一事务保存。"""
        body = state.model_dump_json()
        db.execute(
            "INSERT OR REPLACE INTO deployment_kill_switches VALUES ('account',?)",
            (body,),
        )
        db.execute(
            "INSERT INTO deployment_kill_switch_events(body) VALUES (?)", (body,)
        )
