"""按交易日压缩保存可重建的观察历史，统一追加与查询规则。

Parquet 只承载稳定索引和规范 JSON 正文，避免不同业务事件的嵌套字段发生类型
混合。原子替换只追加已有水位之后的事实，查询继续按指定水位筛选。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
from pydantic_core import from_json

from qrs.data.instruments.calendar import session_date


def read_history(
    path: Path, *, row_digests: list[bytes] | None = None
) -> list[dict[str, Any]]:
    """读取一个完整原子分区并核对正文与索引身份。"""
    with pq.ParquetFile(path, page_checksum_verification=True) as partition:
        return _decode_history(partition.read(), row_digests=row_digests)


def read_indexed_prices(path: Path, instrument_id: str) -> list[dict[str, Any]] | None:
    """只解码索引选中的证券正文；旧分区由完整读取路径核验并缓存。"""
    with pa.OSFile(str(path), "rb") as source:
        parquet = pq.ParquetFile(source)
        if "instrument_id" not in parquet.schema_arrow.names:
            return None
        return _decode_history(
            pq.read_table(
                source,
                filters=[("instrument_id", "=", instrument_id)],
                page_checksum_verification=True,
            )
        )


def _decode_history(
    table: pa.Table, *, row_digests: list[bytes] | None = None
) -> list[dict[str, Any]]:
    """核对读取行的身份、来源水位和可选证券索引。"""
    result = []
    instruments = (
        table["instrument_id"].to_pylist()
        if "instrument_id" in table.column_names
        else None
    )
    columns = (
        table["payload"].to_pylist(),
        table["row_key"].to_pylist(),
        table["source_sequence"].to_pylist(),
    )
    for index, (payload, row_key, sequence) in enumerate(zip(*columns, strict=True)):
        value = from_json(payload, cache_strings=True, allow_partial=False)
        if (
            value["row_key"] != row_key
            or value["source_sequence"] != sequence
            or instruments is not None
            and value["instrument_id"] != instruments[index]
        ):
            raise ValueError("观察历史索引与正文不一致")
        if row_digests is not None:
            # 只读查询复用原始正文，不能仅凭行号或正文自报的来源摘要判断内容相同。
            row_digests.append(hashlib.sha256(payload.encode()).digest())
        result.append(value)
    return result


def append_history(path: Path, incoming: list[dict[str, Any]]) -> None:
    """幂等追加规范事实，拒绝同身份改写，关闭写文件后原子发布。"""
    previous = read_history(path) if path.exists() else []
    records = {row["row_key"]: row for row in previous}
    changed = False
    for row in incoming:
        key = row["row_key"]
        if key in records and records[key] != row:
            raise ValueError("观察历史相同身份对应不同内容")
        if key not in records:
            records[key] = row
            changed = True
    if not changed:
        return
    rows = sorted(
        records.values(),
        key=lambda row: (row["source_sequence"], row.get("at", ""), row["row_key"]),
    )
    index_fields = ["row_key", "source_sequence"]
    schema_fields = [("row_key", pa.string()), ("source_sequence", pa.int64())]
    if path.name == "prices.parquet":
        index_fields.append("instrument_id")
        schema_fields.append(("instrument_id", pa.string()))
    schema = pa.schema([*schema_fields, ("payload", pa.string())])
    table = pa.Table.from_pylist(
        [
            {
                **{field: row[field] for field in index_fields},
                "payload": json.dumps(
                    row, ensure_ascii=False, sort_keys=True, allow_nan=False
                ),
            }
            for row in rows
        ],
        schema=schema,
    )
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        pq.write_table(table, temporary, compression="zstd", write_page_checksum=True)
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def archive_records(
    directory: Path,
    rows: list[dict[str, Any]],
    calendar: str = "XNYS",
    timezone: str = "America/New_York",
) -> None:
    """以源身份幂等追加按日明细，公开水位过滤允许尚未切换视图的尾部。"""
    if not rows:
        return
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        session = session_date(
            row.get(
                "at",
                row.get("decision_at", row.get("broker_at", row["recorded_at"])),
            ),
            calendar,
            timezone,
        )
        group = (
            "prices"
            if row["kind"] == "market_bar"
            else "equity"
            if row["kind"] == "equity"
            else "snapshots"
            if row["kind"] == "snapshot"
            else "events"
        )
        grouped.setdefault(f"{session}/{group}", []).append(row)
    for partition, data in grouped.items():
        incoming = []
        for row in data:
            suffix = row.get(
                "candidate_id", row.get("exec_id", row.get("intent_id", ""))
            )
            incoming.append(
                {**row, "row_key": f"{row['event_id']}:{row['kind']}:{suffix}"}
            )
        append_history(directory / "history" / f"{partition}.parquet", incoming)


def read_history_range(
    path: Path, after_sequence: int, through_sequence: int
) -> list[dict[str, Any]]:
    """只读取固定归并水位内的新事实，过滤尚未提交视图的文件尾部。"""
    return _decode_history(
        pq.read_table(
            path,
            filters=[
                ("source_sequence", ">", after_sequence),
                ("source_sequence", "<=", through_sequence),
            ],
            page_checksum_verification=True,
        )
    )
