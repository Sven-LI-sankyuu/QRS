"""以账户内不可变工件承接已提交分钟，运行日志只保存内容引用。

历史原文按内容摘要保存，读取时同时核验账户、大小、摘要和行数。工件长期保留，
运行清理不删除该目录；旧日志内嵌分钟继续按原顺序读取。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from qrs.data.instruments.market_data_contracts import MarketMinute


def publish_market_history(
    account: Path, account_digest: str, bars: list[dict[str, Any]]
) -> dict[str, Any]:
    """在账户目录冻结一次增量历史，已有同内容文件必须完整一致。"""
    if not bars:
        raise ValueError("历史工件不能为空")
    rows = [MarketMinute.model_validate(row).model_dump(mode="json") for row in bars]
    body = {"schema_version": "1.0", "account_digest": account_digest, "bars": rows}
    raw = json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    data = gzip.compress(raw, mtime=0)
    digest = hashlib.sha256(data).hexdigest()
    directory = account / "market_history"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{digest}.json.gz"
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError("历史工件同一身份的内容发生变化")
    else:
        fd, name = tempfile.mkstemp(prefix=".pending-", dir=directory)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return {
        "path": str(path.resolve()),
        "sha256": digest,
        "size": len(data),
        "rows": len(rows),
        "account_digest": account_digest,
    }


def read_market_history(
    reference: dict[str, Any], account_digest: str
) -> list[dict[str, Any]]:
    """读取已冻结的分钟原文，任何丢失、损坏或账户错配都明确失败。"""
    path = Path(reference["path"])
    if (
        reference["account_digest"] != account_digest
        or not path.is_absolute()
        or path.name != reference["sha256"] + ".json.gz"
        or path.parent.name != "market_history"
    ):
        raise ValueError("历史引用身份、账户或路径不符")
    data = path.read_bytes()
    if (
        len(data) != reference["size"]
        or hashlib.sha256(data).hexdigest() != reference["sha256"]
    ):
        raise ValueError("历史工件摘要或大小不符")
    body = json.loads(gzip.decompress(data))
    if (
        body["schema_version"] != "1.0"
        or body["account_digest"] != account_digest
        or len(body["bars"]) != reference["rows"]
    ):
        raise ValueError("历史工件合同或行数不符")
    return body["bars"]


def market_history_bars(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """按事件顺序展开已核验引用及本次新增分钟，不产生策略信号。"""
    seen = set()
    for reference in payload.get("history_references", []):
        digest = reference["sha256"]
        if digest in seen:
            raise ValueError("同一行情事件重复引用历史工件")
        seen.add(digest)
        yield from read_market_history(reference, payload["history_account_digest"])
    yield from payload["bars"]
