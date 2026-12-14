"""把外部数据流程发布的不可变输入串行交给券商运行时。

此模块只管理文件摘要、可用时刻和发布顺序。策略负责解释表内容，数据获取流程
负责生成表；发布使用原子文件和连续摘要链，运行日志记录实际消费时刻。
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator, model_serializer

from qrs.contracts import StrictModel
from qrs.io import read_json
from qrs.storage.event_journal import _event_digest, _exclusive_publish
from qrs.storage.locking import exclusive_lock


class StrategyInputRevision(StrictModel):
    """引用一个已发布输入版本，不改变策略参数及账户配置。"""

    sequence: int = Field(ge=1)
    strategy_id: str = Field(min_length=1)
    source_revision: str = Field(min_length=1)
    available_at: datetime
    published_at: datetime
    symbols: list[str]
    inputs: dict[str, dict[str, str]]
    previous_digest: str | None
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    publish_before: datetime | None = None
    committed_at: datetime | None = None

    @field_validator("available_at", "published_at", "publish_before", "committed_at")
    @classmethod
    def timezone_required(cls, value: datetime | None) -> datetime | None:
        """拒绝没有时区的来源时间。"""
        if value is not None and value.tzinfo is None:
            raise ValueError("输入版本时间必须包含时区")
        return value

    @model_serializer(mode="wrap")
    def preserve_legacy_fields(self, handler: Any) -> dict[str, Any]:
        """旧修订的序列化字节与摘要保持不变。"""
        row = handler(self)
        for field in ("publish_before", "committed_at"):
            if row.get(field) is None:
                row.pop(field, None)
        return row


def input_revision_digest(row: StrategyInputRevision) -> str:
    """内容摘要绑定截止；实际提交时间来自同一摘要的发布凭证。"""
    return _event_digest(
        row.model_dump(mode="json", exclude={"digest", "committed_at"})
    )


def _revision_manifest(directory: Path, digest: str) -> Path:
    """保留失败或中断发布的原始清单，便于核对与再发布。"""
    return directory / "revision-manifests" / f"{digest}.json"


def _revision_receipt(directory: Path, digest: str) -> Path:
    """凭证与修订内容绑定，跨文件复制保留原提交时钟。"""
    return directory / "commit-receipts" / f"{digest}.json"


class InputRevisionPending(ValueError):
    """不可变原文已落盘，尚未取得可消费的提交凭证。"""

    def __init__(self, revision: StrategyInputRevision) -> None:
        """保留待确认原文的身份，以便写者显式恢复中断。"""
        super().__init__("日包尚无实际完成链接的提交凭证")
        self.revision = revision


def _commit_time(directory: Path, row: StrategyInputRevision) -> datetime:
    """读取实际完成链接后生成的原始时间凭证，拒绝晚到或身份错误。"""
    path = _revision_receipt(directory, row.digest)
    try:
        receipt = read_json(path)
    except FileNotFoundError:
        raise InputRevisionPending(row) from None
    committed = datetime.fromisoformat(receipt["committed_at"])
    if (
        receipt.get("schema_version") != 1
        or receipt.get("revision_digest") != row.digest
        or committed.tzinfo is None
        or row.publish_before is None
        or not row.published_at <= committed < row.publish_before
    ):
        raise ValueError("日包实际提交时间或凭证身份不符合发布截止")
    return committed


def revision_directory_stamp(directory: Path) -> tuple[int, int | None] | None:
    """只有清单或凭证目录变化时重新读取完整连续链。"""
    if not directory.exists():
        return None
    receipts = directory / "commit-receipts"
    return (
        directory.stat().st_mtime_ns,
        receipts.stat().st_mtime_ns if receipts.exists() else None,
    )


def read_input_revision(
    path: Path, index: int, previous_digest: str | None
) -> StrategyInputRevision:
    """核对一条发布记录，并附带由实际原始发布读取的提交时钟。"""
    row = StrategyInputRevision.model_validate_json(path.read_text())
    if path.name != f"{index:020d}.json" or row.sequence != index:
        raise ValueError("输入版本序列存在缺口")
    if row.previous_digest != previous_digest or row.digest != input_revision_digest(
        row
    ):
        raise ValueError("输入版本摘要链不一致")
    if row.available_at > row.published_at or row.committed_at is not None:
        raise ValueError("输入版本可用或发布时间无效")
    if row.publish_before is not None:
        return row.model_copy(update={"committed_at": _commit_time(path.parent, row)})
    return row


def verify_input_files(inputs: dict[str, dict[str, str]]) -> None:
    """验证明确路径与摘要，禁止输入原文被修改。"""
    for name, row in inputs.items():
        if set(row) != {"path", "sha256"}:
            raise ValueError(f"输入 {name} 必须仅包含 path 和 sha256")
        if hashlib.sha256(Path(row["path"]).read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(f"输入文件摘要不一致: {name}")


def read_input_revisions(directory: Path) -> list[StrategyInputRevision]:
    """完整检查发布序列；缺口、摘要冲突和时间倒退均失败。"""
    result: list[StrategyInputRevision] = []
    previous = None
    published_at: datetime | None = None
    paths = sorted(directory.glob("*.json"))
    for index, path in enumerate(paths, start=1):
        try:
            row = read_input_revision(path, index, previous)
        except InputRevisionPending:
            if index != len(paths):
                raise
            break
        effective_time = row.committed_at or row.published_at
        if published_at is not None and effective_time < published_at:
            raise ValueError("输入版本可用或发布时间无效")
        verify_input_files(row.inputs)
        result.append(row)
        previous, published_at = row.digest, effective_time
    return result


def require_session_input(
    directory: Path, digest: str, strategy_id: str, deadline: datetime, now: datetime
) -> StrategyInputRevision:
    """以交易日历给出的截止时刻验收指定输入，普通发布和未提交尾部均不可用。"""
    if deadline.tzinfo is None or now.tzinfo is None:
        raise ValueError("输入核验时钟必须包含时区")
    for row in read_input_revisions(directory):
        if row.digest != digest:
            continue
        if (
            row.strategy_id != strategy_id
            or row.publish_before != deadline
            or row.committed_at is None
            or row.available_at > now
            or row.committed_at > now
        ):
            raise ValueError("输入身份、提交时间或目标时段截止不符")
        return row
    raise ValueError("指定输入未发布或尚无提交凭证")


def _archive_file(path: Path, directory: Path) -> dict[str, str]:
    """完整写入内容寻址文件，以硬链接发布并验证已有同名内容。"""
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{digest}{path.suffix}"
    if not target.exists():
        descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.link(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    if target.read_bytes() != content:
        raise ValueError("输入归档内容冲突")
    return {"path": str(target.resolve()), "sha256": digest}


def publish_input_revision(
    directory: Path,
    *,
    strategy_id: str,
    source_revision: str,
    available_at: datetime,
    symbols: list[str],
    inputs: dict[str, Path],
    publish_before: datetime | None = None,
) -> StrategyInputRevision:
    """归档来源文件并原子发布一次更新；相同来源重复发布保持幂等。"""
    if available_at.tzinfo is None or available_at > datetime.now(UTC):
        raise ValueError("输入可用时刻缺少时区或位于未来")
    if publish_before is not None and (
        publish_before.tzinfo is None or available_at >= publish_before
    ):
        raise ValueError("输入可用时刻已达发布截止，或截止时刻缺少时区")
    if len(symbols) != len(set(symbols)) or not inputs:
        raise ValueError("输入为空或证券列表重复")
    with exclusive_lock(directory / "publish.lock"):
        previous = read_input_revisions(directory)
        tail = directory / f"{len(previous) + 1:020d}.json"
        if tail.exists() and read_json(tail)["source_revision"] == source_revision:
            raise ValueError("来源已存在未获提交凭证的尾部，禁止重签")
        archived = {
            name: _archive_file(path, directory / "artifacts")
            for name, path in inputs.items()
        }
        for row in previous:
            if row.source_revision == source_revision:
                if (
                    row.strategy_id != strategy_id
                    or row.inputs != archived
                    or row.symbols != sorted(symbols)
                    or row.available_at != available_at
                    or row.publish_before != publish_before
                ):
                    raise ValueError("同一来源版本的输入内容或截止约束发生变化")
                return row
        published_at = datetime.now(UTC)
        if publish_before is not None and published_at >= publish_before:
            raise ValueError("日包归档已达发布截止，禁止发布过期输入")
        values: dict[str, Any] = dict(
            sequence=len(previous) + 1,
            strategy_id=strategy_id,
            source_revision=source_revision,
            available_at=available_at.isoformat(),
            published_at=published_at.isoformat(),
            symbols=sorted(symbols),
            inputs=archived,
            previous_digest=previous[-1].digest if previous else None,
        )
        row = StrategyInputRevision.model_validate(
            {**values, "digest": "0" * 64, "publish_before": publish_before}
        )
        row = row.model_copy(update={"digest": input_revision_digest(row)})
        path = directory / f"{row.sequence:020d}.json"
        _recover_pending_tail(path, row.sequence, row.previous_digest)
        if publish_before is None:
            _exclusive_publish(path, row.model_dump(mode="json"))
            return row
        return _publish_timed_revision(path, row, publish_before)


def _recover_pending_tail(
    path: Path, sequence: int, previous_digest: str | None
) -> None:
    """发布锁内只清理未获凭证的中断尾部，并保留冻结原文。"""
    if not path.exists():
        return
    try:
        read_input_revision(path, sequence, previous_digest)
    except InputRevisionPending as pending:
        archived = _revision_manifest(path.parent, pending.revision.digest)
        if archived.read_bytes() != path.read_bytes():
            raise ValueError("中断日包的出版原文与归档不同") from pending
        path.unlink()
    else:
        raise ValueError("发布链在核验后发生变化，不能覆盖已提交清单")


def _publish_timed_revision(
    path: Path, row: StrategyInputRevision, deadline: datetime
) -> StrategyInputRevision:
    """先完成清单写入与同步，再用原子链接记录可验证的真实发布时刻。"""
    staged = _revision_manifest(path.parent, row.digest)
    _exclusive_publish(staged, row.model_dump(mode="json"))
    if datetime.now(UTC) >= deadline:
        raise ValueError("日包同步已达到发布截止，未发布过期输入")
    os.link(staged, path)
    committed_at = datetime.now(UTC)
    if committed_at >= deadline:
        path.unlink()
        raise ValueError("日包实际完成链接已达到发布截止，未发布过期输入")
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    _exclusive_publish(
        _revision_receipt(path.parent, row.digest),
        {
            "schema_version": 1,
            "revision_digest": row.digest,
            "committed_at": committed_at.isoformat(),
        },
    )
    return row.model_copy(update={"committed_at": committed_at})
