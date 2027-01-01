"""一个账户同一时间只允许一个发送者。原账和新建账分开处理。"""

import socket
import time
from contextlib import contextmanager

from qrs.io import read_json, sha256_file
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock

from .account import Denied
from .journal import cursor_path


@contextmanager
def _exclusive(r):
    """从核验到断开一直持锁。不同工作区使用同一账户时仍然互斥。"""
    with socket.socket(socket.AF_UNIX) as hold:
        hold.bind("\0qrs-owner-" + r.key)
        with (
            exclusive_lock(r.owner.with_suffix(".lock")),
            exclusive_lock(r.account / "sender.lock"),
        ):
            yield


@contextmanager
def sender(r, *, action, previous, paper):
    """与在用系统争用同一主机锁，不读取旧账户数据库。"""
    r.account.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _exclusive(r):
        if action in {"resume", "upgrade"}:
            if previous or not r.owner.is_file():
                raise Denied("缺少已登记发送方")
            registered = read_json(r.owner).get("execution", {}).get("account")
            # 早期登记把路径放在文件信息的第一项。原登记保留，重连只认原账。
            ledger = (
                registered[0]
                if isinstance(registered, list) and registered
                else registered
            )
            if ledger != str(r.ledger):
                raise Denied("已登记账户账本与本次发送目标不符")
        elif action in {"claim", "restore"}:
            evidence = sha256_file(r.owner) if r.owner.exists() else None
            if any(
                path.exists() or path.is_symlink()
                for path in (
                    r.ledger,
                    r.venue,
                    cursor_path(r.ledger),
                    cursor_path(r.venue),
                )
            ):
                raise Denied("接管需要新的空库")
            if previous != evidence:
                raise Denied("先核实旧发送者和未结责任，并绑定当前登记摘要")
            if evidence and (action == "restore") != (
                "execution" in read_json(r.owner)
            ):
                raise Denied("存储丢失与首次接管需要不同的操作")
            if action == "restore" and (not evidence or paper):
                raise Denied("本地撮合库丢失或缺少接管凭证")
        else:
            raise Denied("必须明确接管或重连")

        def bind():
            """完成新账建账后原子签收，旧登记保留原件。"""
            if action in {"claim", "restore"}:
                if evidence:
                    if sha256_file(r.owner) != evidence:
                        raise Denied("接管期间登记已变")
                    atomic_json(
                        r.account / f"previous-{evidence}.json", read_json(r.owner)
                    )
                atomic_json(
                    r.owner,
                    dict(
                        execution={"account": str(r.ledger)},
                        claimed=time.time(),
                        previous=evidence,
                    ),
                )

        yield bind
