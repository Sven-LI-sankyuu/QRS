"""由原维护服务轮换发布已提交的账户事实。每个账户独立限时，索引与交易都不等待。"""

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime

from qrs.brokers.accounts.evidence import watermark
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.storage.atomic import atomic_json

from .broker_observation import account_database, publish_broker_observation
from .observation_contracts import generation_access, read_generation


def journal_pending(settings, key, marks):
    """决策落账可晚于最后一次账户巡查，独立比较已提交序号。"""
    root = settings.storage_root / "deployments" / key / "journals"
    paths = {p.parent.name: p for p in root.glob("*/events.sqlite3")}
    if set(marks) - paths.keys():
        raise ValueError("已发布的策略事件日志缺失")
    for name, path in paths.items():
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
        ) as db:
            last = db.execute("SELECT MAX(sequence) FROM events").fetchone()[0] or 0
        if last != marks.get(name, {}).get("sequence", 0):
            return True
    return False


def pending(settings, instance, *, scheduled=False):
    """用同一短读事务取得高水位，旧视图或失败任务从已发布的游标追赶。"""
    path = account_database(settings, instance)
    if instance.metadata.get("observation_source") == "statement" or not path.is_file():
        return False
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    ) as db:
        db.execute("BEGIN")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='broker_observations'"
        ).fetchone():
            return False
        latest = db.execute("SELECT MAX(rowid) FROM broker_observations").fetchone()[0]
        if not latest:
            return False
        proof = watermark(db)
        fees = (
            db.execute("SELECT MAX(rowid) FROM broker_statement_entries").fetchone()[0]
            or 0
        )
        status = db.execute(
            "SELECT body FROM broker_runtime_status WHERE id=1"
        ).fetchone()
    if not status:
        return False
    directory = settings.storage_root / "deployment_views" / instance.deployment_id
    if not (directory / "latest.json").exists():
        return True
    if scheduled:
        # 调度主循环只读取原子发布的轻量游标，不取展示锁。真实发布仍重新验代。
        cursor = directory / "broker_cursor.json"
        if not cursor.is_file():
            return True
        try:
            state = json.loads(cursor.read_bytes())
            if not isinstance(state.get("decision_journals"), dict):
                return True
            if state["generation"] != json.loads(
                (directory / "latest.json").read_bytes()
            )["generation"] or any(
                type(state[k]) is not int for k in ("snapshots", "statements")
            ):
                return True
        except (KeyError, TypeError, AttributeError, ValueError):
            return True
    else:
        state = read_generation(directory, private=True)
    if not scheduled and (latest < state["snapshots"] or fees < state["statements"]):
        raise ValueError("券商账本序号落后于已发布事实")
    return (
        proof != state.get("execution_evidence", [0, 0])
        or latest != state["snapshots"]
        or fees != state["statements"]
        or json.loads(status[0]).get("updated_at") != state.get("runtime_updated_at")
        or journal_pending(
            settings, instance.deployment_id, state.get("decision_journals", {})
        )
    )


def publish_pending(settings, key, *, external=False):
    """外部发布者只核实其完整视图。游标依据当前代生成，禁止用先前任务的结果回写。"""
    instance = Deployments(settings).get(key)
    folder = settings.storage_root / "deployment_views" / key
    pointer = folder / "latest.json"
    result = None
    if not external and pending(settings, instance):
        result = publish_broker_observation(settings, key)
    if not pointer.is_file():
        return result
    with generation_access(folder):
        generation = json.loads(pointer.read_bytes())["generation"]
        state = read_generation(folder, private=True, generation=generation)
        view = read_generation(folder, generation=generation)
        execution = view["execution_view"]
        runtime = execution["health"]["updated_at"]
        if (
            view["deployment_id"] != key
            or execution["source_sequence"] != state["snapshots"]
            or execution["account_digest"] != instance.account_digest
            or view["source_watermarks"]["broker-statements"]["sequence"]
            != state["statements"]
            or state.get("runtime_updated_at", runtime) != runtime
        ):
            raise ValueError("账户观察代与发布游标不一致")
        atomic_json(
            folder / "broker_cursor.json",
            dict(
                generation=generation,
                revision=view["revision"],
                snapshots=state["snapshots"],
                decision_journals=state.get("decision_journals", {}),
                statements=state["statements"],
                execution_evidence=state.get("execution_evidence", [0, 0]),
                runtime_updated_at=runtime,
                as_of=execution["as_of"],
            ),
        )
    return result


class BrokerSchedule:
    """隔离展示锁与维护主循环，回收挂起的单次工作进程。"""

    def __init__(self, settings, *, external_publishers=()):
        """展示入口与交易进程不共享锁、进程或连接。"""
        self.settings = settings
        self.external = frozenset(external_publishers)
        self.running = {}
        self.next_poll = 0
        self.last_started = None

    def tick(self):
        """每个账户最多一项，写失败只留下诊断并保留最后的完整代。"""
        now = time.monotonic()
        for key, (child, started, log, folder) in list(self.running.items()):
            if child.poll() is None:
                if now - started < 45:
                    continue
                child.kill()
                continue
            log.close()
            del self.running[key]
            outcome = "failed"
            if child.returncode == 0:
                try:
                    behind = pending(
                        self.settings,
                        Deployments(self.settings).get(key),
                        scheduled=True,
                    )
                    outcome = (
                        ("waiting_publisher" if key in self.external else "catching_up")
                        if behind
                        else "checked"
                    )
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                    logging.getLogger(__name__).exception("账户发布后核对失败 %s", key)
            atomic_json(
                folder / "publication.json",
                dict(
                    state=outcome,
                    publisher="external" if key in self.external else "maintenance",
                    returncode=child.returncode,
                    at=datetime.now(UTC).isoformat(),
                    elapsed_ms=round((now - started) * 1000),
                ),
            )
        if now < self.next_poll:
            return bool(self.running)
        self.next_poll = now + 5
        registry = Deployments(self.settings)
        keys = registry.identities()
        if self.last_started in keys:
            split = keys.index(self.last_started) + 1
            keys = keys[split:] + keys[:split]
        for key in keys:
            if len(self.running) >= 4:
                break
            if key in self.running:
                continue
            folder = self.settings.storage_root / "deployment_views" / key
            folder.mkdir(parents=True, exist_ok=True)
            try:
                instance = registry.get(key)
                if (
                    instance.metadata.get("observation_source") == "statement"
                    or not account_database(self.settings, instance).exists()
                ):
                    continue
                if not pending(self.settings, instance, scheduled=True):
                    continue
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                atomic_json(
                    folder / "publication.json",
                    dict(
                        state="failed",
                        error=type(exc).__name__,
                        at=datetime.now(UTC).isoformat(),
                    ),
                )
                continue
            log = (folder / "publication.log").open("ab")
            env = dict(
                os.environ,
                QRS_STORAGE_ROOT=str(self.settings.storage_root),
                QRS_RUNTIME_ROOT=str(self.settings.runtime_root),
            )
            if self.settings.workspace_root:
                env["QRS_WORKSPACE"] = str(self.settings.workspace_root)
            else:
                env.pop("QRS_PROJECT_ROOT", None)
                env.pop("QRS_WORKSPACE", None)
            try:
                child = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        __spec__.name,
                        key,
                        *(["--external"] if key in self.external else []),
                    ],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            except OSError:
                log.close()
                raise
            self.last_started = key
            self.running[key] = (child, now, log, folder)
        return bool(self.running)

    def close(self):
        """维护退出时只回收自己启动的展示子进程。"""
        for child, _, log, _ in self.running.values():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            log.close()
        self.running.clear()


if __name__ == "__main__":
    from qrs.config import get_settings

    parser = argparse.ArgumentParser()
    parser.add_argument("key")
    parser.add_argument("--external", action="store_true")
    args = parser.parse_args()
    publish_pending(get_settings(), args.key, external=args.external)
