"""同一账户只设一个发送者。换账本时交接未结责任，重启沿用原登记。"""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from qrs.io import read_json, write_private_bytes
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def host_state_root():
    """主机账户登记在当前用户的工作区之外，交接与发送使用同一位置。"""
    import pwd

    return (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state").resolve()


def account_digest(broker, snapshot):
    """所有入口复用券商核验后的命名范围，盈透已返回摘要。"""
    return snapshot_digest(broker.adapter_id, snapshot.account_id)


def snapshot_digest(adapter_id: str, account_id: str) -> str:
    """按同一券商约定核对实时快照和已持久化的原始账户字段。"""
    if adapter_id == "ibkr":
        return account_id
    return hashlib.sha256(account_id.encode()).hexdigest()[:20]


def owner_file(session):
    """相同操作系统用户下，实际账户跨工作区共享同一把锁。"""
    identity = [
        session.manifest.broker.kind,
        session.manifest.environment,
        session.manifest.account_digest,
    ]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    state = host_state_root()
    if identity[0] == "mt5":
        broker = session.broker
        actual = hashlib.sha256(broker.identity.encode()).hexdigest()[:20]
        if actual != identity[2] or broker.environment != identity[1]:
            raise PermissionError("broker_account_identity_mismatch")
        legacy = hashlib.sha256(str(broker.login).encode()).hexdigest()[:20]
        old_key = hashlib.sha256(
            json.dumps([*identity[:2], legacy]).encode()
        ).hexdigest()
        if (state / "qrs/account-owners" / (old_key + ".json")).exists() or (
            session.database.parent.parent / legacy / "state.sqlite3"
        ).exists():
            raise PermissionError("旧 MT5 登录号账本需先核实归属和未结责任")
    if session.settings.workspace_root and state.is_relative_to(
        session.settings.workspace_root
    ):
        raise ValueError("账户主机登记须位于工作区外")
    return state / "qrs/account-owners" / (key + ".json")


def location(session):
    """登记实际使用的账户账本。"""
    return {"database": str(session.database.resolve(strict=True))}


def _owns(binding, session):
    """旧登记还有环境信息，仅比较账户账本路径。"""
    return binding.get("location", {}).get("database") == location(session)["database"]


@contextmanager
def host_writer(identity):
    """Linux 内核按账户独占，改登录用户、路径和存储副本不能在同一主机再启动写者。"""
    import socket

    from qrs.storage.locking import ResourceBusy

    with socket.socket(socket.AF_UNIX) as guard:
        try:
            guard.bind("\0qrs-owner-" + identity)
        except OSError as error:
            raise ResourceBusy("本机已有写入者或无法取得内核独占权") from error
        yield


@contextmanager
def writer_lock(session, *, manage=False):
    """发送者终身持有主机锁及状态库锁，观察者不取得授权。"""
    file = owner_file(session)
    with (
        host_writer(file.stem),
        exclusive_lock(file.with_suffix(".lock")),
        exclusive_lock(session.database.with_suffix(".writer.lock")),
    ):
        if manage:
            yield
            return
        # 持锁期间保留这一个登记查询连接，避免每次提交都成为最后关闭日志的连接。
        # 不跨越 yield 持有事务。独立停单、回报、核账仍使用各自的短事务。
        with closing(sqlite3.connect(session.database, check_same_thread=False)) as db:
            db.execute("PRAGMA query_only=ON")
            row = db.execute("SELECT binding FROM account_owner WHERE id=1").fetchone()
            binding = json.loads(row[0]) if row else {}
            if (
                not _owns(binding, session)
                or not file.exists()
                or read_json(file) != binding
            ):
                raise PermissionError("此账本没有账户发送权，请先显式认领或完成交接")
            yield


def ledger_digest(session):
    """从一致的 SQLite 读事务核对模拟账户、订单、持仓和流水的完整内容。"""
    ledger = session.manifest.broker.parameters.get("database")
    if session.manifest.broker.kind != "paper_sim" or not ledger:
        return None
    digest = hashlib.sha256()
    with closing(
        sqlite3.connect(Path(ledger).resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.execute("BEGIN")
        for statement in db.iterdump():
            digest.update(statement.encode() + b"\n")
    return digest.hexdigest()


def transfer(session, action, ticket: Path | None, *, verify):
    """认领和交出均在账户独占锁内完成。"""
    with writer_lock(session, manage=True):
        return _transfer_locked(session, action, ticket, verify=verify)


def _transfer_locked(session, action, ticket, *, verify):
    """持锁核对账户、原账本和单次交接文件。"""
    if action not in {"claim", "release"}:
        raise ValueError("须明确认领或交出账户")
    file = owner_file(session)
    with (
        closing(sqlite3.connect(session.database)) as db,
        db,
    ):
        verify(session, db)
        row = db.execute("SELECT binding FROM account_owner WHERE id=1").fetchone()
        old = json.loads(row[0]) if row else {}
        local = read_json(file) if file.is_file() else {}
        here = location(session)
        prior_hash = hashlib.sha256(
            json.dumps(old, sort_keys=True).encode()
        ).hexdigest()
        proof = (
            hashlib.sha256(ticket.read_bytes()).hexdigest()
            if ticket and ticket.is_file()
            else None
        )
        if local != old and local.get("previous") == prior_hash:
            # 账户登记已经写入，SQLite 事务中断。只补交原动作。
            matching = (
                action == "claim"
                and _owns(local, session)
                and (not old or (proof and old.get("handover") == proof))
            ) or (
                action == "release"
                and _owns(old, session)
                and proof
                and local.get("handover") == proof
            )
            if not matching:
                raise PermissionError("账户交接中断，请用原动作和交接文件恢复")
            binding = local
        elif action == "release":
            if proof and old == local and proof == old.get("handover"):
                return {"status": "released"}
            if not ticket or old != local or not _owns(old, session):
                raise PermissionError("须由当前账户所有者交出，并指定交接文件")
            secret = hmac.digest(
                old["generation"].encode(), file.stem.encode(), "sha256"
            )
            digest = hashlib.sha256(secret).hexdigest()
            if ticket.exists() and proof != digest:
                raise FileExistsError("交接文件已存在且与本次交出无关")
            if not ticket.exists():
                write_private_bytes(ticket, secret)
            binding = {
                "handover": digest,
                "ledger": ledger_digest(session),
                "previous": prior_hash,
            }
        elif _owns(old, session) and old == local:
            return {"status": "owned"}
        else:
            if ticket:
                if (
                    not proof
                    or old.get("handover") != proof
                    or old.get("ledger") != ledger_digest(session)
                    or (local and local != old)
                ):
                    raise PermissionError("账户交接文件、账本或发送权登记不一致")
            elif old or local:
                raise PermissionError("该账户已有归属，须从原账本交接")
            binding = {
                "location": here,
                "generation": secrets.token_hex(32),
                "previous": prior_hash,
            }
        if (
            action == "claim"
            and ticket
            and (ledger := session.manifest.broker.parameters.get("database"))
        ):
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='active_sender'"
            ).fetchone():
                db.execute(
                    "UPDATE active_sender SET ledger=? WHERE id=1",
                    (str(Path(ledger).resolve(strict=True)),),
                )
        db.execute(
            "INSERT OR REPLACE INTO account_owner VALUES(1,?)", (json.dumps(binding),)
        )
        atomic_json(file, binding)
    return {"status": "released" if action == "release" else "owned"}
