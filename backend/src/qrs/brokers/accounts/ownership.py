"""在账户状态库和主机本地同时登记发送权，交接前核对无在途委托。"""

import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from qrs.io import read_json, write_private_bytes
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def host_state_root():
    """主机账户登记在当前用户的工作区之外，交接与发送使用同一位置。"""
    import pwd

    return (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state").resolve()


def recipient_id():
    """以机器、系统用户和主机登记目录标识接收方，回执仅公开摘要。"""
    machine = Path("/etc/machine-id")
    identity = [
        platform.node(),
        machine.read_text().strip() if machine.is_file() else "",
        os.getuid(),
        str(host_state_root()),
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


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
    """绑定持久账户库和工作区的实际位置，复制和换路径必须交接。"""
    db = session.database.resolve(strict=True)
    stat = db.stat()
    root = session.settings.workspace_root
    return {
        "workspace": str((root or db.parent).resolve()),
        "database": str(db),
        "host": platform.node(),
        "device": stat.st_dev,
        "inode": stat.st_ino,
    }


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
            if (
                not row
                or not file.exists()
                or (
                    read_json(file) != json.loads(row[0])
                    or json.loads(row[0]).get("location") != location(session)
                )
            ):
                raise PermissionError("此工作区没有账户发送权，请先显式认领或完成交接")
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


def transfer(
    session, action, ticket: Path | None, *, verify, recipient: str | None = None
):
    """第一次认领、原所有者交出、接收同一账本均要求已连接且已对账。"""
    with writer_lock(session, manage=True):
        return _transfer_locked(
            session, action, ticket, verify=verify, recipient=recipient
        )


def recover_paper_owner(
    session: Any,
    destroyed_host: str,
    *,
    verify: Callable[[sqlite3.Connection], dict[str, Any]],
    confirm_review: str | None = None,
    previous_workspace: Path | None = None,
) -> dict[str, Any]:
    """仅在原节点销毁、共享登记和原账本仍在时更换模拟账户的主机绑定。"""
    manifest = session.manifest
    if (
        manifest.environment != "paper"
        or manifest.broker.kind not in {"ibkr", "alpaca"}
        or (manifest.broker.kind == "alpaca") != (previous_workspace is not None)
        or not destroyed_host
        or destroyed_host == platform.node()
        or not session.database.is_file()
    ):
        raise PermissionError("失联交接仅限原主机已销毁且有相应核对证据的模拟账户")
    file = owner_file(session)
    with (
        writer_lock(session, manage=True),
        closing(
            sqlite3.connect(session.database.as_uri() + "?mode=rw", uri=True)
        ) as db,
        db,
    ):
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT binding FROM account_owner WHERE id=1").fetchone()
        if not row or file.is_symlink() or not file.is_file():
            raise PermissionError("缺少原账户登记")
        old, local, here = json.loads(row[0]), read_json(file), location(session)
        prior = old.get("location", {})
        if (
            prior.get("host") != destroyed_host
            or not old.get("generation")
            or prior.get("workspace")
            != (
                str(previous_workspace.resolve(strict=True))
                if previous_workspace
                else here["workspace"]
            )
            or any(prior.get(k) != here[k] for k in ("database", "inode"))
        ):
            raise PermissionError("旧主机、工作区或共享账本不符，禁止接管副本")
        previous = hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()
        review = dict(
            destroyed_host=destroyed_host,
            previous=previous,
            recipient=recipient_id(),
            account_digest=manifest.account_digest,
            **verify(db),
        )
        if previous_workspace:
            if not review.get("flat_cash_evidence") or not review.get("shutdown"):
                raise PermissionError("空仓模拟迁移缺少完整停机和整户对账")
            review.update(
                source_workspace=prior["workspace"], target_workspace=here["workspace"]
            )
        digest = hashlib.sha256(json.dumps(review, sort_keys=True).encode()).hexdigest()
        if old != local and not (
            local.get("previous") == previous
            and local.get("location") == here
            and local.get("recovery") == review
            and local.get("generation")
        ):
            raise PermissionError("共享登记与账本不一致，无法核实原交接")
        if confirm_review is None:
            return dict(status="review", sha256=digest, **review)
        if confirm_review != digest:
            raise PermissionError("交接核对内容变化，请重新核实")
        if old == local:
            local = dict(
                location=here,
                generation=secrets.token_hex(32),
                previous=previous,
                recovery=review,
            )
            atomic_json(file, local)
        db.execute(
            "UPDATE account_owner SET binding=? WHERE id=1", (json.dumps(local),)
        )
        return dict(status="recovered_halted", sha256=digest, **review)


def _transfer_locked(session, action, ticket, *, verify, recipient=None):
    """调用者持有主机和账本写锁，认领成功后可以原地继续持锁。"""
    if recipient is not None and (
        action != "release" or not re.fullmatch("[a-f0-9]{64}", recipient)
    ):
        raise ValueError("接收节点须在交出时指定有效的接收方标识")
    destination = recipient or recipient_id()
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
            # 主机凭据已原子发布而 SQLite 事务中断；只有原动作与账本相符才补交。
            matching = (
                action == "claim"
                and local.get("location") == here
                and (
                    not old
                    or (
                        old.get("handover") == proof
                        and old.get("recipient") == destination
                    )
                )
            ) or (
                action == "release"
                and old.get("location") == here
                and proof
                and local.get("handover") == proof
                and local.get("recipient") == destination
            )
            if not matching:
                raise PermissionError("账户交接中断，请用原动作和交接文件恢复")
            binding = local
        elif action == "release":
            if (
                proof
                and old == local
                and proof == old.get("handover")
                and old.get("recipient") == destination
            ):
                return {"status": "released"}
            if not ticket or old != local or old.get("location") != here:
                raise PermissionError("须由当前账户所有者交出，并指定交接文件")
            secret = hmac.digest(
                old["generation"].encode(), (file.stem + destination).encode(), "sha256"
            )
            digest = hashlib.sha256(secret).hexdigest()
            if ticket.exists() and proof != digest:
                raise FileExistsError("交接文件已存在且与本次交出无关")
            if not ticket.exists():
                write_private_bytes(ticket, secret)
            binding = {
                "handover": digest,
                "recipient": destination,
                "ledger": ledger_digest(session),
                "previous": prior_hash,
            }
        elif old.get("location") == here and old == local:
            return {"status": "owned"}
        elif ticket:
            if (
                not proof
                or old.get("recipient") != destination
                or old.get("handover") != proof
                or old.get("ledger") != ledger_digest(session)
                or (local and local != old)
            ):
                raise PermissionError("账户交接文件、接收节点、账本或本机所有权不一致")
            binding = {
                "location": here,
                "generation": secrets.token_hex(32),
                "previous": prior_hash,
            }
        elif old or local:
            raise PermissionError("该账户已有归属，须从原工作区交接")
        else:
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
            stat = Path(ledger).stat()
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='active_sender'"
            ).fetchone():
                db.execute(
                    "UPDATE active_sender SET ledger=? WHERE id=1",
                    (f"{stat.st_dev}:{stat.st_ino}",),
                )
        db.execute(
            "INSERT OR REPLACE INTO account_owner VALUES(1,?)", (json.dumps(binding),)
        )
        atomic_json(file, binding)
    return {"status": "released" if action == "release" else "owned"}
