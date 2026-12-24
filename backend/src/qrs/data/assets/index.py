"""管理标准源、数据版本和目录查询的可重建索引。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.archives import verified_archives
from qrs.data.assets.feeds import initialize_feed_tables
from qrs.io import read_json
from qrs.storage.sqlite_index import SQLiteIndex, readonly_rows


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
    ) -> dict | None:
        """新增或刷新由同一 manifest 标识的数据索引。"""
        from qrs.data.pipelines.timing import stage
        from qrs.data.query.data_catalog import catalog_item

        with stage("registration"):
            row = {**manifest, "path": str(path), "status": status}
            payload, identity = catalog_item(row, expected=manifest)
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO datasets(source_id,dataset_id,revision,
                        status,path,created_at)
                    VALUES (:source_id,:dataset_id,:revision,:status,:path,:created_at)
                    ON CONFLICT(source_id,dataset_id,revision) DO UPDATE SET
                        status=excluded.status,path=excluded.path
                    """,
                    row,
                )
                self._update_projection(connection, row, payload, identity)
        if status != "passed":
            return None
        from qrs.data.sources.feed_sources import merge_registered_dataset

        with stage("merge"):
            return merge_registered_dataset(
                self,
                manifest,
                path,
                accept_historical_revision=accept_historical_revision,
                preserve_daily_gaps=preserve_daily_gaps,
            )

    @staticmethod
    def _update_projection(connection, row, payload, identity):
        """只更新仍指向已核验原件的目录项。"""
        connection.execute(
            """UPDATE datasets SET list_json=?, metadata_identity=?, audit_state=?,
            eligibility=?,data_kind=? WHERE source_id=? AND dataset_id=?
            AND revision=? AND path=? AND status=?""",
            (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                identity,
                payload["audit_state"],
                payload["eligibility"],
                payload["data_kind"],
                row["source_id"],
                row["dataset_id"],
                row["revision"],
                row["path"],
                row["status"],
            ),
        )

    def refresh_dataset_index(self, *, full=False) -> list[tuple[str, ...]]:
        """按版本汇总所有异常，保留其他版本的有效索引。"""
        from qrs.data.query.data_catalog import catalog_item

        archives = verified_archives(self.settings, full=full)
        updates, errors = [], []
        found = set()
        for row in self._rows("SELECT * FROM datasets ORDER BY created_at DESC"):
            try:
                key = tuple(row[k] for k in ("source_id", "dataset_id", "revision"))
                if key in archives:
                    if Path(row["path"]) != archives[key]:
                        raise ValueError("原始引用位置改变")
                    found.add(key)
                    continue
                result = catalog_item(row if not full else {**row, "list_json": None})
                if result:
                    updates.append((row, *result))
            except (ValueError, KeyError, TypeError, OSError) as exc:
                errors.append(
                    f"{row['source_id']}/{row['dataset_id']}@{row['revision']}: {exc}"
                )
        if updates:
            with self._connect() as connection:
                for update in updates:
                    self._update_projection(connection, *update)
        if found != archives.keys():
            errors.append(f"归档原始引用缺失 {archives.keys() - found}")
        if errors:
            raise ValueError("数据目录核验失败\n" + "\n".join(errors))

        return sorted(found)

    def dataset_summaries(self, *, all_versions: bool = False) -> list[dict[str, Any]]:
        """SQL 选择最新版本或完整版本目录，绝不把主体清单送入列表。"""
        archived = self.refresh_dataset_index()
        where = ""
        args = []
        if archived:
            placeholders = ",".join(["(?,?,?)"] * len(archived))
            where = f" WHERE (source_id,dataset_id,revision) NOT IN ({placeholders})"
            args = [v for key in archived for v in key]
        from .reference_access import check_dataset_access

        rows = self._rows(
            "SELECT * FROM datasets"
            + where
            + " ORDER BY created_at DESC, revision DESC",
            tuple(args),
        )
        seen, visible = set(), []
        for row in rows:
            key = (row["source_id"], row["dataset_id"])
            if not all_versions and key in seen:
                continue
            try:
                check_dataset_access(self.settings, *key, row["revision"])
            except PermissionError:
                continue
            visible.append(json.loads(row["list_json"]))
            seen.add(key)
        return visible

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
        from .reference_access import check_dataset_access

        check_dataset_access(self.settings, source, dataset, revision)
        return rows[0]

    def _scan_datasets(self) -> list[tuple[object, ...]]:
        """扫描并校验不可变 Dataset manifests 与质量报告。"""
        rows, _, errors = audit_catalog(self.settings, full=True)
        if errors:
            raise ValueError("重建时发现异常数据版本\n" + "\n".join(errors))
        return rows

    def list_datasets(self) -> list[dict[str, Any]]:
        """返回按创建时间倒序排列的数据索引。"""
        return self._rows(
            "SELECT source_id,dataset_id,revision,status,path,created_at "
            "FROM datasets ORDER BY created_at DESC"
        )


def audit_catalog(settings: Settings, *, full: bool):
    """扫描磁盘原件，不初始化数据库。全量核验同时重算归档和原件的内容摘要。"""
    rows: list[tuple[object, ...]] = []
    errors = []
    pattern = "*/datasets/*/revisions/*/manifest.json"
    for manifest_path in sorted(settings.data_sources_root.glob(pattern)):
        try:
            rows.append(_scan_revision(settings, manifest_path))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append(f"{manifest_path} {exc}")
    from qrs.data.query.data_catalog import catalog_item

    archived = verified_archives(settings, full=full)
    missing = archived.keys() - {row[:3] for row in rows}
    if missing:
        errors.append(f"归档原始引用缺失 {missing}")
    for source, dataset, revision, status, path, created in rows:
        if (source, dataset, revision) in archived:
            continue
        try:
            catalog_item(
                dict(
                    source_id=source,
                    dataset_id=dataset,
                    revision=revision,
                    status=status,
                    path=path,
                    created_at=created,
                )
            )
        except (ValueError, KeyError, OSError, TypeError) as exc:
            errors.append(f"{source}/{dataset}@{revision} {exc}")
    return rows, sorted(archived), errors


def _scan_revision(settings: Settings, manifest_path: Path) -> tuple[object, ...]:
    """从原始清单恢复一个版本。缺失时间或错误路径不能用文件时间代替。"""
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
        settings.data_sources_root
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
        str(read_json(report_path)["status"]) if report_path.is_file() else "pending"
    )
    return (
        manifest["source_id"],
        manifest["dataset_id"],
        manifest["revision"],
        status,
        str(revision_path),
        manifest["created_at"],
    )


class ReadonlyDataIndex(DataIndex):
    """复用数据查询方法，通过诊断的只读连接访问索引，空目录不建表。"""

    def __init__(self, settings: Settings):
        """只绑定现有索引位置。"""
        self.settings = settings

    def _rows(self, sql, parameters=()):
        """在尚未初始化的工作区返回空清单，其他 SQL 错误直接暴露。"""
        return readonly_rows(self.settings.registry_path, sql, parameters)
