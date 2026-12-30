"""保存只读券商快照和成交事实，以账户锁和原子文件支持 节点重启恢复。"""

from __future__ import annotations

import fcntl
import getpass
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.config import get_settings
from qrs.io import publish_json as publish_json
from qrs.io import sha256_file

from .ibkr import IbkrConnectionConfig

if TYPE_CHECKING:
    from .connection_profiles import IbkrConnectionProfile


def account_directory(config: IbkrConnectionConfig | IbkrConnectionProfile) -> Path:
    """按环境和账户摘要定位长期交易事实。"""
    return (
        get_settings().storage_root
        / "trading"
        / config.environment.value
        / config.account_digest
    )


class PaperQuoteReview(BaseModel):
    """操作人逐票核验的只读记录。只允许原模拟行情连接试订，不携带决策价格。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    profile_id: str = Field(min_length=1)
    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    connection: str = Field(pattern=r"^[0-9a-f]{32}$")
    client_id: int = Field(gt=0)
    request: int = Field(gt=0)
    instrument_id: str = Field(min_length=1)
    checked_at: AwareDatetime
    recorded_at: AwareDatetime
    operator: str = Field(min_length=1)
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    conflict_cleared: bool
    entitlement_verified: bool

    def verify(self, config, connection, client_id, now):
        """拒绝跨账户、跨连接、预签、过期和不完整的确认。"""
        if not (
            config.environment.value == "paper"
            and config.profile_id == self.profile_id
            and config.account_digest == self.account_digest
            and self.connection == connection
            and self.client_id == client_id
            and self.conflict_cleared
            and self.entitlement_verified
            and self.checked_at <= self.recorded_at <= now
            and (now - self.checked_at).total_seconds() <= 30
        ):
            raise PermissionError("模拟行情核验身份、时刻或权限不符")


def review_paper_quote(
    profile,
    *,
    connection,
    client_id,
    request,
    instrument_id,
    checked_at,
    evidence: Path,
    conflict_cleared,
    entitlement_verified,
):
    """保存操作人对原请求的复核原件。连接仍须在有效期内核实原拒绝及新回报。"""
    if not evidence.is_file() or not evidence.stat().st_size:
        raise ValueError("缺少本次核验依据")
    row = PaperQuoteReview(
        profile_id=profile.profile_id,
        account_digest=profile.account_digest,
        connection=connection,
        client_id=client_id,
        request=request,
        instrument_id=instrument_id,
        checked_at=checked_at,
        recorded_at=datetime.now(UTC),
        operator=getpass.getuser(),
        evidence_sha256=sha256_file(evidence),
        conflict_cleared=conflict_cleared,
        entitlement_verified=entitlement_verified,
    )
    row.verify(profile, connection, client_id, datetime.now(UTC))
    name = f"{request}-{row.checked_at.astimezone(UTC):%Y%m%dT%H%M%S%f}.json"
    path = account_directory(profile) / "quote-reviews" / connection / name
    publish_json(path, row.model_dump(mode="json"))
    return dict(state="recorded", request=request, receipt=str(path))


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
