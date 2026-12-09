"""管理标准源、数据版本和目录查询的可重建索引。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.feeds import initialize_feed_tables
from qrs.io import (
    read_json,
)
from qrs.storage.sqlite_index import SQLiteIndex


class DataIndex(SQLiteIndex):
    """负责数据目录的登记、索引及检索。"""

    def __init__(self, settings: Settings) -> None:
        """初始化数据域的表和查询字段。"""
        super().__init__(settings)
        with self._connect() as connection:
            initialize_feed_tables(connection)
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS datasets (
                    source_id TEXT NOT NULL,
                    dataset_id TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    status TEXT NOT NULL,
                    path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (source_id, dataset_id, revision)
                );
            """)
            dataset_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(datasets)")
            }
            for column in (
                "list_json",
                "metadata_identity",
                "audit_state",
                "eligibility",
                "data_kind",
            ):
                if column not in dataset_columns:
                    connection.execute(
                        f'ALTER TABLE datasets ADD COLUMN "{column}" TEXT'
                    )
            connection.executescript("""
                CREATE INDEX IF NOT EXISTS idx_datasets_latest
                ON datasets(source_id, dataset_id, created_at DESC, revision DESC);
                CREATE TRIGGER IF NOT EXISTS invalidate_dataset_list
                AFTER UPDATE OF status, path ON datasets
                BEGIN
                    UPDATE datasets SET list_json=NULL, metadata_identity=NULL
                    WHERE source_id=NEW.source_id AND dataset_id=NEW.dataset_id
                      AND revision=NEW.revision;
                END;
            """)

    def register_dataset(
        self,
        manifest: dict[str, Any],
        status: str,
        path: Path,
        *,
        accept_historical_revision: bool = False,
        preserve_daily_gaps: bool = False,
    ) -> None:
        """新增或刷新由同一 manifest 标识的数据索引。"""
        from qrs.data.assets.catalog_contracts import DataKind

        DataKind(manifest.get("data_kind", manifest.get("data_type", "equity_bars")))
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO datasets(
                    source_id, dataset_id, revision, status, path, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, dataset_id, revision) DO UPDATE SET
                    status=excluded.status,
                    path=excluded.path
                """,
                (
                    manifest["source_id"],
                    manifest["dataset_id"],
                    manifest["revision"],
                    status,
                    str(path),
                    manifest["created_at"],
                ),
            )

        self.refresh_dataset_index()

        if status == "passed":
            from qrs.data.sources.feed_sources import merge_registered_dataset

            merge_registered_dataset(
                self,
                manifest,
                path,
                accept_historical_revision=accept_historical_revision,
                preserve_daily_gaps=preserve_daily_gaps,
            )

    def refresh_dataset_index(self) -> None:
        """核对轻量文件身份，只对变动清单重建可丢弃目录。"""
        from qrs.data.query.data_catalog import (
            _metadata_identity,
            dataset_projection,
            dataset_summary,
        )

        updates = []
        for row in self._rows("SELECT * FROM datasets ORDER BY created_at DESC"):
            identity = "data-catalog-2:" + json.dumps(
                _metadata_identity(Path(row["path"]))
            )
            if row.get("list_json") and row.get("metadata_identity") == identity:
                continue
            payload = dataset_projection(dataset_summary(row))
            if (
                "data-catalog-2:" + json.dumps(_metadata_identity(Path(row["path"])))
                != identity
            ):
                raise ValueError("数据清单在目录构建期间变化")
            updates.append(
                (
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    identity,
                    payload["audit_state"],
                    payload["eligibility"],
                    payload["data_kind"],
                    row["source_id"],
                    row["dataset_id"],
                    row["revision"],
                )
            )
        if updates:
            with self._connect() as connection:
                connection.executemany(
                    "UPDATE datasets SET list_json=?, metadata_identity=?, "
                    "audit_state=?, "
                    "eligibility=?, data_kind=? "
                    "WHERE source_id=? AND dataset_id=? AND revision=?",
                    updates,
                )

    def dataset_summaries(self, *, all_versions: bool = False) -> list[dict[str, Any]]:
        """SQL 选择最新版本或完整版本目录，绝不把主体清单送入列表。"""
        self.refresh_dataset_index()
        sql = "SELECT list_json FROM datasets ORDER BY created_at DESC, revision DESC"
        if not all_versions:
            sql = """SELECT list_json FROM (
                SELECT list_json, created_at, revision,
                    ROW_NUMBER() OVER (PARTITION BY source_id, dataset_id
                        ORDER BY created_at DESC, revision DESC) AS position
                FROM datasets
            ) WHERE position=1 ORDER BY created_at DESC, revision DESC"""
        return [json.loads(row["list_json"]) for row in self._rows(sql)]

    def dataset_record(
        self, source: str, dataset: str, revision: str
    ) -> dict[str, Any]:
        """按完整数据身份定位详情，内部路径只用于读取。"""
        rows = self._rows(
            "SELECT source_id,dataset_id,revision,status,path,created_at FROM datasets "
            "WHERE source_id=? AND dataset_id=? AND revision=?",
            (source, dataset, revision),
        )
        if len(rows) != 1:
            raise KeyError("数据版本未登记")
        return rows[0]

    def _scan_datasets(self) -> list[tuple[object, ...]]:
        """扫描并校验不可变 Dataset manifests 与质量报告。"""
        rows: list[tuple[object, ...]] = []
        pattern = "*/datasets/*/revisions/*/manifest.json"
        for manifest_path in sorted(self.settings.data_sources_root.glob(pattern)):
            manifest = read_json(manifest_path)
            required = {
                "source_id",
                "dataset_id",
                "revision",
                "created_at",
            }
            missing = required - manifest.keys()
            if missing:
                raise ValueError(
                    f"Dataset manifest 缺少字段 {sorted(missing)}: {manifest_path}"
                )
            revision_path = manifest_path.parent
            expected = (
                self.settings.data_sources_root
                / str(manifest["source_id"])
                / "datasets"
                / str(manifest["dataset_id"])
                / "revisions"
                / str(manifest["revision"])
            )
            if revision_path != expected:
                raise ValueError(f"Dataset manifest 身份与路径不一致: {manifest_path}")
            report_path = revision_path / "quality_report.json"
            status = (
                str(read_json(report_path)["status"])
                if report_path.is_file()
                else "pending"
            )
            rows.append(
                (
                    manifest["source_id"],
                    manifest["dataset_id"],
                    manifest["revision"],
                    status,
                    str(revision_path),
                    manifest["created_at"],
                )
            )
        return rows

    def list_datasets(self) -> list[dict[str, Any]]:
        """返回按创建时间倒序排列的数据索引。"""
        return self._rows(
            "SELECT source_id,dataset_id,revision,status,path,created_at "
            "FROM datasets ORDER BY created_at DESC"
        )
