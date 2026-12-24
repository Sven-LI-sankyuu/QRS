"""供因子和回测查询按页读取已发布运行的表格工件。"""

from __future__ import annotations

import json
from typing import Any, cast

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as pads
import pyarrow.parquet as pq

from qrs.config import Settings
from qrs.experiment.artifacts.lifecycle import require_artifacts
from qrs.experiment.definition.index import Registry


class RunTableReader:
    """把已校验的 Parquet 工件转换为有界的只读记录。"""

    def __init__(self, settings: Settings, registry: Registry) -> None:
        """绑定所属工作区和工件索引。"""
        self.settings = settings
        self.registry = registry

    def _run_table(self, run_id: str, name: str, limit: int) -> list[dict[str, Any]]:
        """按批读取 Run Parquet 工件，只物化响应所需的前 N 行。"""
        if limit < 1 or limit > 50_000:
            raise ValueError("limit 必须位于 1 到 50000")
        run_path = self.registry.get_run_path(run_id)
        if run_path.name.startswith("."):
            raise FileNotFoundError(f"Run 尚未发布结果工件: {run_id}")
        from qrs.data.assets.reference_access import check_run_access

        check_run_access(self.settings, run_path)
        require_artifacts(run_path, [name])
        path = run_path / name
        if not path.is_file():
            raise FileNotFoundError(f"Run 没有 {name} 工件: {run_id}")
        batch = next(pq.ParquetFile(path).iter_batches(batch_size=limit), None)
        if batch is None:
            return []
        return self._arrow_records(pa.Table.from_batches([batch]).slice(0, limit))

    def _arrow_page(
        self, scanner: pads.Scanner, offset: int, limit: int
    ) -> list[dict[str, Any]]:
        """从 Arrow 批流中跳过 offset，只保留当前页所需记录。"""
        skipped = 0
        remaining = limit
        pages: list[pa.RecordBatch] = []
        for batch in scanner.to_batches():
            if skipped + batch.num_rows <= offset:
                skipped += batch.num_rows
                continue
            local_offset = max(0, offset - skipped)
            selected = batch.slice(local_offset, remaining)
            if selected.num_rows:
                pages.append(selected)
                remaining -= selected.num_rows
            skipped += batch.num_rows
            if remaining == 0:
                break
        if not pages:
            return []
        return self._arrow_records(pa.Table.from_batches(pages))

    def _arrow_records(self, table: pa.Table) -> list[dict[str, Any]]:
        """保留日期字段与完整日内时间戳，按 ISO 和原纳秒精度输出 JSON。"""
        records = cast(
            list[dict[str, Any]],
            json.loads(
                table.to_pandas().to_json(
                    orient="records",
                    date_format="iso",
                    date_unit="ns",
                    double_precision=15,
                )
            ),
        )
        for field in table.schema:
            if pa.types.is_floating(field.type):
                import math

                for record, number in zip(
                    records, table.column(field.name).to_pylist(), strict=True
                ):
                    record[field.name] = (
                        number if number is not None and math.isfinite(number) else None
                    )
                continue
            if not (pa.types.is_date(field.type) or pa.types.is_timestamp(field.type)):
                continue
            values = table.column(field.name).to_pandas()
            daily = pa.types.is_date(field.type) or (
                field.name == "date"
                and field.type.tz is None
                and (values.dropna() == values.dropna().dt.normalize()).all()
            )
            # Pandas 的 JSON 转换在部分版本会丢失时区时间戳的纳秒，逐值保留原精度。
            for record, value in zip(records, values, strict=True):
                record[field.name] = (
                    None
                    if pd.isna(value)
                    else str(value)[:10]
                    if daily
                    else value.isoformat().replace("+00:00", "Z")
                )
        return records

    def _arrow_time_scalar(self, field: pa.Field, raw: str) -> pa.Scalar:
        """按 Parquet 日期字段类型严格解析筛选边界。"""
        value = pd.Timestamp(raw)
        if pa.types.is_date(field.type):
            return pa.scalar(value.date(), type=field.type)
        if pa.types.is_timestamp(field.type):
            if field.type.tz:
                value = (
                    value.tz_localize("UTC")
                    if value.tzinfo is None
                    else value.tz_convert("UTC")
                )
            elif value.tzinfo is not None:
                value = value.tz_localize(None)
            return pa.scalar(value.to_pydatetime(), type=field.type)
        raise ValueError(f"筛选字段 {field.name} 不是日期或时间戳")
