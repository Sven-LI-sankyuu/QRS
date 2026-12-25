"""保存只读券商快照和成交事实，以账户锁和原子文件支持 节点重启恢复。"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from qrs.config import get_settings
from qrs.io import publish_json as publish_json

from .ibkr import IbkrConnectionConfig


def account_directory(config: IbkrConnectionConfig) -> Path:
    """按环境和账户摘要定位长期交易事实。"""
    return (
        get_settings().storage_root
        / "trading"
        / config.environment.value
        / config.account_digest
    )


@contextmanager
def account_lock(directory: Path) -> Iterator[None]:
    """非阻塞获取账户写锁，进程退出由内核释放，禁止删除锁文件。"""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    with (directory / "account.lock").open("a", encoding="utf-8") as handle:
        os.chmod(handle.name, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("同一账户已有进程持有交易状态锁") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def archive_executions(directory: Path, executions: list[dict[str, Any]]) -> int:
    """按 execId 归档；时区文本按实际时刻核对，原件保留，其他事实严格一致。"""
    import hashlib

    added = 0
    for execution in executions:
        identity = execution.get("exec_id")
        if not isinstance(identity, str) or not identity:
            raise ValueError("成交缺少 execId")
        name = hashlib.sha256(identity.encode()).hexdigest()
        path = directory / "executions" / f"{name}.json"
        if path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous != execution:
                from .ibkr_session import execution_time

                same_instant = {
                    **previous,
                    "broker_time": execution.get("broker_time"),
                } == execution and execution_time(
                    previous["broker_time"]
                ) == execution_time(execution["broker_time"])
                if not same_instant:
                    raise ValueError("相同 execId 对应不同成交事实，需要人工核对")
        else:
            publish_json(path, execution)
            added += 1
    return added


def gateway_directory(config: IbkrConnectionConfig) -> Path:
    """按实际回环 API 端口协调跨账户客户号和行情额度。"""
    import hashlib

    identity = f"{config.environment.value}:loopback:{config.port}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:20]
    return get_settings(read_only=True).storage_root / "trading_gateways" / digest


@contextmanager
def connection_lock(config: IbkrConnectionConfig) -> Iterator[None]:
    """持有客户号直到连接关闭，进程退出后由系统自动释放。"""
    root = gateway_directory(config)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / f"client-{config.client_id}.lock").open("a") as handle:
        os.chmod(handle.name, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("同一 Gateway 的连接客户号已被其他进程使用") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def account_subscription_lock(config: IbkrConnectionConfig) -> Iterator[None]:
    """独占旧版账户估值流，避免共享网关的另一账户被取消订阅。

    IBKR 的 reqAccountUpdates 在网关内只允许一个账户订阅；多账户同时估值需要
    独立网关或另行实现完整的多账户估值合同。此锁在请求发送前拒绝冲突。
    """
    root = gateway_directory(config)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "account-subscription.lock").open("a") as handle:
        os.chmod(handle.name, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "Gateway 已有账户估值订阅；并行账户读取需要独立 Gateway"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
