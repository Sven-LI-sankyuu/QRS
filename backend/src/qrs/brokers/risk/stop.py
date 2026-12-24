"""持久化账户级停单开关；独立于 Run，跨发布和进程重启保持锁定。"""

import json
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from qrs.data.instruments.clock import SystemClock

_boundary = ContextVar("native_boundary", default=None)


def cross_boundary():
    """原生执行器在最后一个可撤回点调用；返回即视为在途，网络不占用控制锁。"""
    gate = _boundary.get()
    if gate is not None:
        gate()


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
        self._lock = threading.Lock()
        self.blocked = False
        self.epoch = 0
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

    def inhibit(self):
        """先在发送端否决尚未跨过原生边界的请求，账本失败仍保持否决。"""
        with self._lock:
            self.blocked = True
            self.epoch += 1

    def sequence(self):
        """以同一账户事件序号排除先停后恢复的过时计划。"""
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM deployment_kill_switch_events"
            ).fetchone()[0]

    def permit(self, start, *, reduction):
        """控制序号与本机即时否决同时匹配，才可将新风险交给客户端。"""
        if reduction:
            return
        sequence = self.sequence()
        with self._lock:
            if self.blocked or start != (self.epoch, sequence):
                raise PermissionError("account_control_changed")

    def status(self) -> KillSwitchState:
        """每次裁决重新读取，不缓存旧授权。"""
        with closing(sqlite3.connect(self.database, timeout=30)) as db:
            row = db.execute(
                "SELECT body FROM deployment_kill_switches WHERE scope='account'"
            ).fetchone()
        return KillSwitchState.model_validate_json(row[0]) if row else KillSwitchState()

    def halt(
        self,
        reason: str,
        trigger_source="manual",
        operator="system",
        *,
        explicit=False,
        command_id=None,
        ensure_only=False,
    ) -> KillSwitchState:
        """原子锁定且保留首次触发证据，重复风控不会覆盖人工原因。"""
        if not reason.strip() or not operator.strip():
            raise ValueError("停单原因和操作者必须非空")
        if ensure_only and (explicit or command_id or trigger_source != "manual"):
            raise ValueError("人工指令和风控否决必须独立记录")
        if command_id:
            with closing(sqlite3.connect(self.database)) as db:
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='account_stop_commands'"
                ).fetchone():
                    row = db.execute(
                        "SELECT terms,body FROM account_stop_commands WHERE id=?",
                        (command_id,),
                    ).fetchone()
                    if row:
                        if json.loads(row[0]) != [reason, operator, trigger_source]:
                            raise ValueError("停单指令身份冲突")
                        return KillSwitchState.model_validate_json(row[1])
        self.inhibit()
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
            # 受管进程退出时再次核实锁定。与停单同一写事务，不覆盖期间的新否决。
            if ensure_only and previous.state == "halted":
                return previous
            if (
                previous.state == "halted"
                and not explicit
                and not command_id
                and (previous.reason, previous.trigger_source, previous.operator)
                == (reason, trigger_source, operator)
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
            if command_id:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS account_stop_commands(id TEXT "
                    "PRIMARY KEY,terms TEXT NOT NULL,body TEXT NOT NULL)"
                )
                db.execute(
                    "INSERT INTO account_stop_commands VALUES (?,?,?)",
                    (
                        command_id,
                        json.dumps([reason, operator, trigger_source]),
                        state.model_dump_json(),
                    ),
                )
            if previous.state == "halted":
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
        epoch = self.epoch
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
            db.commit()
            with self._lock:
                if epoch != self.epoch:
                    raise PermissionError("恢复期间发生新停单")
                self.blocked = False
                self.epoch += 1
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
