"""维护实验注册、执行状态及可重建索引，按同一事务关联数据与因子目录。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.experiment.artifacts.lifecycle import core_available
from qrs.experiment.definition.contracts import ExperimentContract, RunRecord, RunStatus
from qrs.experiment.query.mt5_metrics import mt5_metrics, posthoc_policy
from qrs.factor.query.index import FactorIndex
from qrs.io import (
    file_lock,
    read_json,
    read_yaml,
    sha256_file,
    write_yaml,
)

EXPERIMENT_SUMMARY_VERSION = "2.0"
EXPERIMENT_LIST_VERSION = "2.0"


class Registry(FactorIndex, DataIndex):
    """登记冻结的实验和运行，重建跨域研究索引。"""

    def __init__(self, settings: Settings) -> None:
        """保存配置并确保数据库 Schema 已建立。"""
        super().__init__(settings)
        self.mt5_policy, self.mt5_version = posthoc_policy(settings)
        self._initialize()
        if self._rows("SELECT run_id FROM runs WHERE status='running' LIMIT 1"):
            try:
                with file_lock(self.run_lock_path):
                    self._recover_interrupted_runs(include_unindexed=False)
            except BlockingIOError:
                pass
        self._backfill_query_index()

    @property
    def run_lock_path(self) -> Path:
        """隔开正在提交的 Run 和需要独占工件事实的索引恢复。"""
        return self.settings.registry_path.parent / "run-publication.lock"

    def _initialize(self) -> None:
        """幂等创建 Dataset、Experiment 和 Run 索引表。"""

        with self._connect() as connection:
            tables = ("experiments", "runs")

            def requires_migration(table):
                """只对旧索引中强制存在策略的列执行迁移。"""
                return any(
                    row[1] == "strategy_id" and row[3]
                    for row in connection.execute(f"PRAGMA table_info({table})")
                )

            if any(requires_migration(table) for table in tables):
                connection.execute("PRAGMA foreign_keys=OFF")
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    for table in tables:
                        if not requires_migration(table):
                            continue
                        schema = connection.execute(
                            "SELECT sql FROM sqlite_master "
                            "WHERE type='table' AND name=?",
                            (table,),
                        ).fetchone()[0]
                        new_schema = schema.replace(
                            table + " (", table + "_nullable (", 1
                        ).replace("strategy_id TEXT NOT NULL", "strategy_id TEXT")
                        if (
                            table + "_nullable (" not in new_schema
                            or "strategy_id TEXT NOT NULL" not in schema
                        ):
                            raise ValueError(f"无法识别研究索引表 {table} 的身份合同")
                        dependencies = connection.execute(
                            "SELECT sql FROM sqlite_master WHERE tbl_name=? "
                            "AND type IN ('index','trigger') AND sql IS NOT NULL",
                            (table,),
                        ).fetchall()
                        connection.execute(new_schema)
                        connection.execute(
                            f"INSERT INTO {table}_nullable SELECT * FROM {table}"
                        )
                        connection.execute(f"DROP TABLE {table}")
                        connection.execute(
                            f"ALTER TABLE {table}_nullable RENAME TO {table}"
                        )
                        for dependency in dependencies:
                            connection.execute(dependency[0])
                    if connection.execute("PRAGMA foreign_key_check").fetchone():
                        raise ValueError("研究索引迁移后发现断开的外键")
                connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS experiments (
                    experiment_id TEXT PRIMARY KEY,
                    strategy_id TEXT,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    path TEXT NOT NULL,
                    summary_version TEXT,
                    summary_json TEXT
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    strategy_id TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    finished_at TEXT,
                    path TEXT NOT NULL,
                    metrics_json TEXT,
                    record_json TEXT,
                    FOREIGN KEY (experiment_id) REFERENCES experiments(experiment_id)
                );
                CREATE INDEX IF NOT EXISTS idx_runs_experiment ON runs(experiment_id);
                CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
                CREATE TABLE IF NOT EXISTS factor_instances (
                    experiment_id TEXT NOT NULL,
                    factor_key TEXT NOT NULL,
                    factor_id TEXT NOT NULL,
                    parameters_json TEXT NOT NULL,
                    processing_json TEXT NOT NULL,
                    PRIMARY KEY (experiment_id, factor_key),
                    FOREIGN KEY (experiment_id) REFERENCES experiments(experiment_id)
                );
                CREATE INDEX IF NOT EXISTS idx_factor_instances_factor
                    ON factor_instances(factor_id);
                """
            )
            experiment_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(experiments)")
            }
            if "summary_version" not in experiment_columns:
                connection.execute(
                    "ALTER TABLE experiments ADD COLUMN summary_version TEXT"
                )
            if "summary_json" not in experiment_columns:
                connection.execute(
                    "ALTER TABLE experiments ADD COLUMN summary_json TEXT"
                )
            for column in (
                "mode",
                "status",
                "source_id",
                "start",
                "end_exclusive",
                "list_json",
                "list_version",
            ):
                if column not in experiment_columns:
                    connection.execute(
                        f'ALTER TABLE experiments ADD COLUMN "{column}" TEXT'
                    )
            connection.executescript("""
                CREATE INDEX IF NOT EXISTS idx_experiments_strategy_mode_created
                    ON experiments(strategy_id, mode, created_at DESC, experiment_id);
                CREATE INDEX IF NOT EXISTS idx_experiments_mode_status_source_created
                    ON experiments(mode, status, source_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_experiments_created
                    ON experiments(created_at DESC, experiment_id);
                CREATE INDEX IF NOT EXISTS idx_experiments_mode_created
                    ON experiments(mode, created_at DESC, experiment_id DESC);
                CREATE INDEX IF NOT EXISTS idx_runs_strategy_status
                    ON runs(strategy_id, status);
                CREATE TRIGGER IF NOT EXISTS invalidate_experiment_list
                AFTER UPDATE OF summary_json, summary_version ON experiments
                WHEN NEW.summary_version IS NULL
                    OR NEW.summary_json IS NOT OLD.summary_json
                BEGIN
                    UPDATE experiments SET list_version=NULL
                    WHERE experiment_id=NEW.experiment_id;
                END;
            """)
            run_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(runs)")
            }
            if "record_json" not in run_columns:
                connection.execute("ALTER TABLE runs ADD COLUMN record_json TEXT")

    def _backfill_query_index(self) -> None:
        """把旧 Registry 的 Run 事实与实验摘要一次性迁移到查询索引。"""
        missing_records = self._rows(
            "SELECT run_id, path FROM runs WHERE record_json IS NULL"
        )
        if missing_records:
            with self._connect() as connection:
                for row in missing_records:
                    payload = read_yaml(Path(str(row["path"])) / "run.yaml")
                    connection.execute(
                        "UPDATE runs SET record_json=? WHERE run_id=?",
                        (
                            json.dumps(payload, ensure_ascii=False, sort_keys=True),
                            row["run_id"],
                        ),
                    )
        stale = self._rows(
            """
            SELECT experiment_id FROM experiments
            WHERE summary_json IS NULL OR summary_version IS NULL
               OR summary_version != ?
            ORDER BY created_at
            """,
            (EXPERIMENT_SUMMARY_VERSION,),
        )
        for row in stale:
            self.refresh_experiment_summary(str(row["experiment_id"]))
        self._refresh_mt5_metrics()
        pending = self._rows(
            "SELECT experiment_id, path, summary_json FROM experiments "
            "WHERE list_version IS NULL OR list_version NOT IN (?, ?) "
            "OR list_json IS NULL",
            (EXPERIMENT_LIST_VERSION, self.mt5_version),
        )
        for row in pending:
            summary = json.loads(row["summary_json"])
            contract = read_yaml(Path(row["path"]) / "experiment.yaml")
            self._store_list_projection(summary, contract)
        pending_previews = self._rows(
            "SELECT summary_json,path FROM experiments WHERE mode='research' "
            "AND json_extract(list_json, '$.research_preview') IS NULL"
        )
        for row in pending_previews:
            self._store_list_projection(
                json.loads(row["summary_json"]),
                read_yaml(Path(row["path"]) / "experiment.yaml"),
            )

    def _refresh_mt5_metrics(self) -> None:
        """仅重建旧 MT5 查询字段。计算在写锁外完成，避免逐实验重读策略和成交。"""
        rows = self._rows(
            """SELECT experiment_id, summary_json, list_json FROM experiments
               WHERE list_version IS NOT NULL AND list_version != ?
               AND json_extract(list_json, '$.selected_engine')='mt5'""",
            (self.mt5_version,),
        )
        if not rows:
            return
        runs = {
            r["run_id"]: r
            for r in self._rows(
                """SELECT run_id, experiment_id, path, metrics_json FROM runs
               WHERE status='completed' AND metrics_json IS NOT NULL
               AND json_extract(metrics_json, '$.engine_id')='mt5'"""
            )
        }
        updates = []
        for row in rows:
            summary, listing = (
                json.loads(row[k]) for k in ("summary_json", "list_json")
            )
            projected = {}
            for view in (summary, listing):
                for key in ("representative_variant", "browser_variant"):
                    variant = view.get(key)
                    if not variant or not variant.get("metrics"):
                        continue
                    rid = variant["result_run_id"]
                    if rid not in projected:
                        run = runs[rid]
                        if run["experiment_id"] != row["experiment_id"]:
                            raise ValueError("MT5 运行归属与目录不一致")
                        projected[rid] = mt5_metrics(
                            json.loads(run["metrics_json"]),
                            Path(run["path"]),
                            rid,
                            self.mt5_policy,
                        )
                    variant["metrics"].update(projected[rid])
            updates.append(
                (
                    json.dumps(summary, ensure_ascii=False),
                    json.dumps(listing, ensure_ascii=False),
                    row,
                )
            )
        with self._connect() as connection:
            for summary_json, list_json, old in updates:
                changed = connection.execute(
                    "UPDATE experiments SET summary_json=? WHERE experiment_id=? "
                    "AND summary_json=? AND list_json=?",
                    (
                        summary_json,
                        old["experiment_id"],
                        old["summary_json"],
                        old["list_json"],
                    ),
                )
                if changed.rowcount:
                    connection.execute(
                        "UPDATE experiments SET list_json=?,list_version=? "
                        "WHERE experiment_id=?",
                        (list_json, self.mt5_version, old["experiment_id"]),
                    )

    def _store_list_projection(
        self,
        summary: dict[str, Any],
        contract: dict[str, Any],
        *,
        include_trend: bool = False,
    ) -> None:
        """仅更新派生检索字段，原始冻结合同和完整摘要保持原样。"""
        from qrs.experiment.query.research_preview import (
            overview_trend,
            research_preview,
        )

        projection = dict(summary)
        projection.update(research_preview(self, summary))
        if include_trend:
            projection.update(overview_trend(self, projection))
        projection["selected_engine"] = (
            summary.get("selected_engine")
            or contract.get("engine")
            or contract["data"].get("engine_id")
            or ("vnpy" if summary["mode"] == "backtest" else "research")
        )
        projection["group"] = contract.get("group")
        projection["tags"] = contract.get("tags", [])
        projection["hypothesis"] = summary["hypothesis"][:180]
        if summary["variant_count"] == 1 and summary["completed_variant_count"] == 1:
            projection["selection_status"] = "single"
        chosen = summary.get("representative_variant") or summary.get("browser_variant")
        parameters = chosen["parameters"] if chosen else contract["strategy_parameters"]
        brief = {
            key: f"{len(value)} 项" if isinstance(value, (dict, list)) else value
            for key, value in list(parameters.items())[:4]
        }
        projection["parameters_summary"] = brief
        projection["symbols"] = contract["data"].get("symbols", [])[:3]
        currency = (contract.get("mt5") or {}).get("currency")
        for field in ("representative_variant", "browser_variant"):
            variant = summary.get(field)
            if variant is None:
                continue
            compact = {
                key: value
                for key, value in variant.items()
                if key
                not in {"executions", "parameters", "metrics", "selection_reason"}
            }
            compact["parameters"] = brief
            metrics = variant.get("metrics")
            compact["metrics"] = (
                {
                    key: metrics.get(key)
                    for key in (
                        "total_return",
                        "annual_return",
                        "sharpe_ratio",
                        "native_sharpe_ratio",
                        "native_max_ddpercent",
                        "posthoc",
                        "total_days",
                        "max_ddpercent",
                        "periods_per_year",
                    )
                }
                | {"currency": metrics.get("currency") or currency}
                if metrics is not None
                else None
            )
            projection[field] = compact
        if projection.get("representative_variant") is not None:
            projection["browser_variant"] = None
        with self._connect() as connection:
            connection.execute(
                """UPDATE experiments SET mode=?, status=?, source_id=?, start=?,
                   end_exclusive=?, list_json=?, list_version=?
                   WHERE experiment_id=?""",
                (
                    summary["mode"],
                    summary["status"],
                    summary["source_id"],
                    summary["start"],
                    summary["end_exclusive"],
                    json.dumps(projection, ensure_ascii=False, separators=(",", ":")),
                    self.mt5_version
                    if projection["selected_engine"] == "mt5"
                    else EXPERIMENT_LIST_VERSION,
                    summary["experiment_id"],
                ),
            )

    def strategy_progress(self) -> dict[str, dict[str, Any]]:
        """单条 SQL 聚合各策略实验数、最近实验及 Run 成败数。"""
        rows = self._rows("""
            WITH experiment_counts AS (
                SELECT strategy_id, COUNT(*) AS experiment_count,
                       MAX(created_at) AS last_experiment_at
                FROM experiments WHERE strategy_id IS NOT NULL GROUP BY strategy_id
            ), run_counts AS (
                SELECT strategy_id,
                       SUM(status = 'completed') AS completed_run_count,
                       SUM(status IN ('failed', 'cancelled')) AS failed_run_count
                FROM runs WHERE strategy_id IS NOT NULL GROUP BY strategy_id
            )
            SELECT e.*, COALESCE(r.completed_run_count, 0) AS completed_run_count,
                   COALESCE(r.failed_run_count, 0) AS failed_run_count
            FROM experiment_counts e LEFT JOIN run_counts r USING(strategy_id)
        """)
        return {row["strategy_id"]: row for row in rows}

    def experiment_page(
        self,
        *,
        group: str | None = None,
        tag: str | None = None,
        mode: str | None = None,
        strategy_id: str | None = None,
        status: str | None = None,
        source_id: str | None = None,
        q: str | None = None,
        start: str | None = None,
        end_exclusive: str | None = None,
        functional_kind: str | None = None,
        business_family: str | None = None,
        offset: int = 0,
        limit: int = 50,
        sort_by: str = "created_at",
        sort_desc: bool = True,
    ) -> dict[str, Any]:
        """按稳定顺序在 SQLite 中筛选、计数和分页，不加载完整摘要。"""
        if offset < 0 or not 1 <= limit <= 50:
            raise ValueError("offset 必须非负，limit 必须位于 1 到 50")
        if mode is not None and mode not in {"research", "backtest"}:
            raise ValueError("实验类别必须为 research 或 backtest")
        if start is not None:
            date.fromisoformat(start)
        if end_exclusive is not None:
            date.fromisoformat(end_exclusive)
        if start and end_exclusive and start >= end_exclusive:
            raise ValueError("区间起点必须早于结束日（不含）")
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (
            ("mode", mode),
            ("strategy_id", strategy_id),
            ("status", status),
            ("source_id", source_id),
        ):
            if value:
                selected = value.split(",")
                clauses.append(f'"{column}" IN ({",".join("?" for _ in selected)})')
                values.extend(selected)
        for key, value in (
            ("strategy_functional_kind", functional_kind),
            ("strategy_business_family", business_family),
        ):
            if value:
                selected = value.split(",")
                clauses.append(
                    f"json_extract(list_json, '$.{key}') "
                    f"IN ({','.join('?' for _ in selected)})"
                )
                values.extend(selected)
        if group:
            clauses.append("json_extract(list_json, '$.group') = ?")
            values.append(group)
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM "
                "json_each(json_extract(list_json, '$.tags')) WHERE value=?)"
            )
            values.append(tag)
        if start:
            clauses.append('"end_exclusive" > ?')
            values.append(start)
        if end_exclusive:
            clauses.append('"start" < ?')
            values.append(end_exclusive)
        if q:
            clauses.append(
                "instr(lower(experiment_id || ' ' || name || ' ' || "
                "COALESCE(strategy_id,'') || ' ' || "
                "json_extract(list_json, '$.strategy_name') || ' ' || "
                "json_extract(summary_json, '$.hypothesis')), lower(?)) > 0"
            )
            values.append(q)
        ordering = {key: f'"{key}"' for key in ("name", "created_at")}
        ordering["variant_count"] = "json_extract(list_json, '$.variant_count')"
        for metric in (
            "total_return",
            "annual_return",
            "sharpe_ratio",
            "native_sharpe_ratio",
            "native_max_ddpercent",
            "max_ddpercent",
            "validationSharpe",
        ):
            key = (
                "validation_sharpe_ratio"
                if metric == "validationSharpe"
                else f"metrics.{metric}"
            )
            ordering[metric] = (
                f"COALESCE(json_extract(list_json, '$.representative_variant.{key}'), "
                f"json_extract(list_json, '$.browser_variant.{key}'))"
            )
            if metric in ("annual_return", "sharpe_ratio"):
                extra = f"metrics.posthoc.{metric}"
                ordering[metric] = (
                    f"COALESCE({ordering[metric]}, "
                    f"json_extract(list_json, '$.representative_variant.{extra}'), "
                    f"json_extract(list_json, '$.browser_variant.{extra}'))"
                )
        if sort_by not in ordering:
            raise ValueError(f"不支持的实验排序字段: {sort_by}")
        order = (
            ordering[sort_by]
            + (" DESC" if sort_desc else " ASC")
            + " NULLS LAST, experiment_id DESC"
        )
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connect() as connection:
            connection.execute("BEGIN")
            total = connection.execute(
                "SELECT COUNT(*) FROM experiments" + where, tuple(values)
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT experiment_id, strategy_id, mode, status, source_id, "
                "start, end_exclusive, list_json, list_version FROM experiments"
                + where
                + f" ORDER BY {order} LIMIT ? OFFSET ?",
                (*values, limit, offset),
            ).fetchall()
            facets = connection.execute(
                "SELECT DISTINCT strategy_id, "
                "json_extract(list_json, '$.strategy_name') AS strategy_name, "
                "source_id, status FROM experiments"
                + (" WHERE mode=?" if mode else ""),
                (mode,) if mode else (),
            ).fetchall()
        items = []
        for row in rows:
            if (
                row["list_version"] not in (EXPERIMENT_LIST_VERSION, self.mt5_version)
                or not row["list_json"]
            ):
                raise RuntimeError(
                    f"Experiment 列表投影缺失或过期: {row['experiment_id']}"
                )
            payload = json.loads(row["list_json"])
            payload.pop("trend", None)
            payload.pop("trend_horizon", None)
            if any(
                payload[key] != row[key]
                for key in (
                    "experiment_id",
                    "strategy_id",
                    "mode",
                    "status",
                    "source_id",
                    "start",
                    "end_exclusive",
                )
            ):
                raise RuntimeError("Experiment 列表投影归属或条件与索引不一致")
            items.append(payload)
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "facets": {
                "strategies": sorted(
                    {
                        row["strategy_id"]: row["strategy_name"]
                        for row in facets
                        if row["strategy_id"] is not None
                    }.items()
                ),
                "sources": sorted({row["source_id"] for row in facets}),
                "statuses": sorted({row["status"] for row in facets}),
            },
        }

    def experiment_factor_ids(self, experiment_id: str) -> list[str]:
        """按稳定身份去重关联因子，不读取参数和结果工件。"""
        return [
            row["factor_id"]
            for row in self._rows(
                "SELECT DISTINCT factor_id FROM factor_instances "
                "WHERE experiment_id=? ORDER BY factor_id",
                (experiment_id,),
            )
        ]

    def register_experiment(self, contract: ExperimentContract, path: Path) -> None:
        """新增实验索引，重复 ID 会明确失败。"""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO experiments(
                    experiment_id, strategy_id, name, created_at, path
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    contract.experiment_id,
                    contract.strategy_id,
                    contract.name,
                    contract.created_at.isoformat(),
                    str(path),
                ),
            )
            connection.executemany(
                """
                INSERT INTO factor_instances(
                    experiment_id, factor_key, factor_id,
                    parameters_json, processing_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                self._factor_instance_rows(contract),
            )
        try:
            self._write_factor_indexes()
            self.refresh_experiment_summary(contract.experiment_id)
        except Exception:
            with self._connect() as connection:
                connection.execute(
                    "DELETE FROM factor_instances WHERE experiment_id=?",
                    (contract.experiment_id,),
                )
                connection.execute(
                    "DELETE FROM experiments WHERE experiment_id=?",
                    (contract.experiment_id,),
                )
            raise

    def register_run(
        self, record: RunRecord, path: Path, *, metrics: dict[str, Any] | None = None
    ) -> None:
        """新增 Run 索引，重复 ID 会明确失败。"""
        with self._connect() as connection:
            parent = connection.execute(
                "SELECT strategy_id FROM experiments WHERE experiment_id=?",
                (record.experiment_id,),
            ).fetchone()
            if parent is None or parent["strategy_id"] != record.strategy_id:
                raise ValueError(
                    f"Run {record.run_id} 的策略与所属实验 "
                    f"{record.experiment_id} 不一致"
                )
            connection.execute(
                """
                INSERT INTO runs(run_id, experiment_id, strategy_id, status,
                    created_at, finished_at, path, metrics_json, record_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.experiment_id,
                    record.strategy_id,
                    record.status.value,
                    record.created_at.isoformat(),
                    record.finished_at.isoformat() if record.finished_at else None,
                    str(path),
                    json.dumps(metrics, ensure_ascii=False, sort_keys=True)
                    if metrics is not None
                    else None,
                    json.dumps(
                        record.model_dump(mode="json"),
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                ),
            )
            connection.execute(
                "UPDATE experiments SET summary_version=NULL WHERE experiment_id=?",
                (record.experiment_id,),
            )
        self.refresh_experiment_summary(record.experiment_id)

    def finish_run(
        self, record: RunRecord, path: Path, metrics: dict[str, Any] | None
    ) -> None:
        """把已提交的终态工件同步到 Run 索引。"""
        with self._connect() as connection:
            indexed = connection.execute(
                "SELECT experiment_id, strategy_id FROM runs WHERE run_id=?",
                (record.run_id,),
            ).fetchone()
            if indexed is not None and (
                indexed["experiment_id"] != record.experiment_id
                or indexed["strategy_id"] != record.strategy_id
            ):
                raise ValueError(f"Run {record.run_id} 的实验和策略归属不能修改")
            cursor = connection.execute(
                """
                UPDATE runs SET status=?, finished_at=?, path=?, metrics_json=?,
                    record_json=?
                WHERE run_id=?
                """,
                (
                    record.status.value,
                    record.finished_at.isoformat() if record.finished_at else None,
                    str(path),
                    json.dumps(metrics, ensure_ascii=False, sort_keys=True)
                    if metrics is not None
                    else None,
                    json.dumps(
                        record.model_dump(mode="json"),
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    record.run_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"Registry 中不存在 Run: {record.run_id}")
            connection.execute(
                "UPDATE experiments SET summary_version=NULL WHERE experiment_id=?",
                (record.experiment_id,),
            )
        self.refresh_experiment_summary(record.experiment_id)

    def clear_run_metrics(self, run_id: str) -> None:
        """在结果冷却后清空可重建的指标索引，保留 Run 执行身份。"""
        row = self._rows("SELECT experiment_id FROM runs WHERE run_id=?", (run_id,))
        if len(row) != 1:
            raise KeyError(f"Registry 中不存在 Run: {run_id}")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE runs SET metrics_json=NULL WHERE run_id=?", (run_id,)
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Registry 中不存在 Run: {run_id}")
            connection.execute(
                "UPDATE experiments SET summary_version=NULL WHERE experiment_id=?",
                (row[0]["experiment_id"],),
            )
        self.refresh_experiment_summary(str(row[0]["experiment_id"]))

    def rebuild(self, *, previous_storage: Path | None = None) -> dict[str, int]:
        """校验事实工件后，在单个事务中完整重建派生索引。"""
        try:
            with file_lock(self.run_lock_path):
                if previous_storage is not None:
                    self._relocate_paths(previous_storage)
                self._recover_interrupted_runs()
                return self._rebuild()
        except BlockingIOError as exc:
            raise RuntimeError(
                "有 Run 正在执行或维护，请待提交后再重建 Registry"
            ) from exc

    def _relocate_paths(self, previous: Path) -> None:
        """移动存储后在一个事务中核对并重定位派生路径，冻结合同保持原样。"""
        from qrs.io import sha256_file

        if not previous.is_absolute():
            raise ValueError("原存储位置必须是绝对路径")
        current = self.settings.storage_root.resolve()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for table, index_key, descriptor in (
                ("experiments", "experiment_id", "experiment.yaml"),
                ("runs", "run_id", "run.yaml"),
                ("datasets", "revision", "manifest.json"),
                ("feed_revisions", "revision", "manifest.json"),
            ):
                for row in db.execute(f"SELECT * FROM {table}").fetchall():
                    old = Path(row["path"])
                    if not old.is_relative_to(previous):
                        continue
                    destination = current / old.relative_to(previous)
                    evidence = destination / descriptor
                    if destination != destination.resolve() or not evidence.is_file():
                        raise ValueError(
                            f"迁移的事实文件缺失或路径含链接：{destination}"
                        )
                    body = read_yaml(evidence)
                    if body.get(index_key) != row[index_key]:
                        raise ValueError(f"迁移的事实身份不匹配：{destination}")
                    if (
                        table == "feed_revisions"
                        and sha256_file(evidence) != row["manifest_sha256"]
                    ):
                        raise ValueError("标准数据版本摘要不匹配")
                    db.execute(
                        f"UPDATE {table} SET path=? WHERE path=?",
                        (str(destination), str(old)),
                    )

    def _rebuild(self) -> dict[str, int]:
        """从最终目录构建索引，调用方持有独占 Run 提交锁。"""
        datasets = self._scan_datasets()
        experiments = self._scan_experiments()
        runs = self._scan_runs(experiments)
        with self._connect() as connection:
            connection.execute("DELETE FROM factor_instances")
            connection.execute("DELETE FROM runs")
            connection.execute("DELETE FROM experiments")
            connection.execute("DELETE FROM datasets")
            connection.executemany(
                """
                INSERT INTO datasets(source_id, dataset_id, revision, status,
                    path, created_at) VALUES (?, ?, ?, ?, ?, ?)
                """,
                datasets,
            )
            connection.executemany(
                """
                INSERT INTO experiments(experiment_id, strategy_id, name,
                    created_at, path) VALUES (?, ?, ?, ?, ?)
                """,
                experiments.values(),
            )
            connection.executemany(
                """
                INSERT INTO runs(run_id, experiment_id, strategy_id, status,
                    created_at, finished_at, path, metrics_json, record_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                runs,
            )
            factor_rows: list[tuple[object, ...]] = []
            for experiment_id in sorted(experiments):
                contract_path = (
                    Path(str(experiments[experiment_id][4])) / "experiment.yaml"
                )
                contract = ExperimentContract.model_validate(read_yaml(contract_path))
                factor_rows.extend(self._factor_instance_rows(contract))
            connection.executemany(
                """
                INSERT INTO factor_instances(
                    experiment_id, factor_key, factor_id,
                    parameters_json, processing_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                factor_rows,
            )
        self._write_factor_indexes()
        for experiment_id in sorted(experiments):
            self.refresh_experiment_summary(experiment_id)
        return {
            "datasets": len(datasets),
            "experiments": len(experiments),
            "runs": len(runs),
        }

    def _scan_experiments(self) -> dict[str, tuple[object, ...]]:
        """扫描并严格解析冻结 Experiment 合同。"""
        rows: dict[str, tuple[object, ...]] = {}
        for contract_path in sorted(
            self.settings.experiments_root.glob("*/experiment.yaml")
        ):
            contract = ExperimentContract.model_validate(read_yaml(contract_path))
            if contract.experiment_id != contract_path.parent.name:
                raise ValueError(f"Experiment 身份与路径不一致: {contract_path}")
            if contract.experiment_id in rows:
                raise ValueError(f"Experiment 身份重复: {contract.experiment_id}")
            rows[contract.experiment_id] = (
                contract.experiment_id,
                contract.strategy_id,
                contract.name,
                contract.created_at.isoformat(),
                str(contract_path.parent),
            )
        return rows

    def _scan_runs(
        self, experiments: dict[str, tuple[object, ...]]
    ) -> list[tuple[object, ...]]:
        """扫描 Run 事实，并验证所属 Experiment 与完成态指标。"""
        rows: list[tuple[object, ...]] = []
        seen: set[str] = set()
        for run_path in sorted(
            self.settings.experiments_root.glob("*/runs/*/run.yaml")
        ):
            if run_path.parent.name.startswith("."):
                continue
            record = RunRecord.model_validate(read_yaml(run_path))
            if record.run_id != run_path.parent.name:
                raise ValueError(f"Run 身份与路径不一致: {run_path}")
            if record.experiment_id != run_path.parents[2].name:
                raise ValueError(f"Run 所属 Experiment 与路径不一致: {run_path}")
            if record.experiment_id not in experiments:
                raise ValueError(f"Run 引用了不存在的 Experiment: {run_path}")
            if record.strategy_id != experiments[record.experiment_id][1]:
                raise ValueError(f"Run 与所属 Experiment 的策略不一致: {run_path}")
            if record.run_id in seen:
                raise ValueError(f"Run 身份重复: {record.run_id}")
            seen.add(record.run_id)
            metrics_path = run_path.parent / "metrics.json"
            state_path = run_path.parent / "artifact_state.json"
            state = read_json(state_path) if state_path.is_file() else None
            cold = not core_available(state)
            if (
                record.status.value == "completed"
                and not metrics_path.is_file()
                and not cold
            ):
                raise ValueError(f"completed Run 缺少 metrics.json: {run_path.parent}")
            metrics = (
                read_json(metrics_path)
                if record.status is RunStatus.COMPLETED and not cold
                else None
            )
            rows.append(
                (
                    record.run_id,
                    record.experiment_id,
                    record.strategy_id,
                    record.status.value,
                    record.created_at.isoformat(),
                    record.finished_at.isoformat() if record.finished_at else None,
                    str(run_path.parent),
                    json.dumps(metrics, ensure_ascii=False, sort_keys=True)
                    if metrics is not None
                    else None,
                    json.dumps(
                        record.model_dump(mode="json"),
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )
            )
        return rows

    def _recover_interrupted_runs(self, *, include_unindexed: bool = True) -> None:
        """把没有存活执行者的暂存 Run 终结为失败，并补齐已发布的索引。"""
        pending = {
            row["run_id"]: row
            for row in self._rows(
                "SELECT * FROM runs WHERE status IN ('pending', 'running')"
            )
            if include_unindexed or row["status"] == "running"
        }
        for temporary in self.settings.experiments_root.glob("*/runs/.run-*.tmp"):
            run_id = temporary.name[1:-4]
            if "." in run_id:
                continue
            final = temporary.parent / run_id
            source = temporary / "run.yaml"
            indexed = pending.get(run_id)
            if not include_unindexed and indexed is None:
                continue
            if final.exists() or (not source.is_file() and indexed is None):
                continue
            if not source.is_file() and (
                indexed is None or indexed.get("record_json") is None
            ):
                continue
            record = RunRecord.model_validate(
                read_yaml(source)
                if source.is_file()
                else json.loads(indexed["record_json"])
            )
            if (
                record.run_id != run_id
                or record.experiment_id != temporary.parents[1].name
            ):
                raise ValueError(f"暂存 Run 身份与目录不一致: {temporary}")
            record.status = RunStatus.FAILED
            record.finished_at = datetime.now(UTC)
            record.failure_stage = "interrupted"
            record.error = "执行进程在提交 Run 前中断"
            write_yaml(source, record.model_dump(mode="json"))
            with (temporary / "logs.txt").open("a", encoding="utf-8") as log:
                log.write(f"\n{record.error}\n")
            (temporary / "manifest.json").unlink(missing_ok=True)
            (temporary / "metrics.json").unlink(missing_ok=True)
            temporary.rename(final)
            if indexed is None and self._rows(
                "SELECT experiment_id FROM experiments WHERE experiment_id=?",
                (record.experiment_id,),
            ):
                self.register_run(record, final)
        for run_id, row in pending.items():
            final = (
                self.settings.experiments_root / row["experiment_id"] / "runs" / run_id
            )
            source = final / "run.yaml"
            if not source.is_file():
                continue
            record = RunRecord.model_validate(read_yaml(source))
            if record.run_id != run_id or record.experiment_id != row["experiment_id"]:
                raise ValueError(f"Run 索引与已发布文件身份不一致: {source}")
            if record.status in {RunStatus.PENDING, RunStatus.RUNNING}:
                raise ValueError(f"最终 Run 目录包含非终态记录: {source}")
            metrics = None
            if record.status is RunStatus.COMPLETED:
                manifest = read_json(final / "manifest.json")
                metrics_path = final / "metrics.json"
                digests = {
                    entry["path"]: entry["sha256"] for entry in manifest["files"]
                }
                if manifest["run_id"] != run_id or any(
                    sha256_file(path) != digests[path.name]
                    for path in (source, metrics_path)
                ):
                    raise ValueError(f"已提交 Run 清单与索引恢复证据不一致: {final}")
                metrics = read_json(metrics_path)
            self.finish_run(record, final, metrics)

    def list_experiments(self) -> list[dict[str, Any]]:
        """返回实验索引和从 Runs 推导的状态。"""
        rows = self._rows(
            """
            SELECT experiment_id, strategy_id, name, created_at, path
            FROM experiments ORDER BY created_at DESC
            """
        )
        for row in rows:
            run_statuses = [
                item["status"]
                for item in self._rows(
                    "SELECT status FROM runs WHERE experiment_id=?",
                    (row["experiment_id"],),
                )
            ]
            row["status"] = derive_experiment_status(run_statuses)
        return rows

    def get_experiment(self, experiment_id: str) -> dict[str, Any]:
        """返回一项实验索引及其从 Runs 推导的状态。"""
        rows = self._rows(
            "SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)
        )
        if len(rows) != 1:
            raise KeyError(f"Registry 中不存在 {experiment_id}")
        row = rows[0]
        statuses = [
            str(item["status"])
            for item in self._rows(
                "SELECT status FROM runs WHERE experiment_id=?", (experiment_id,)
            )
        ]
        row["status"] = derive_experiment_status(statuses)
        return row

    def list_experiment_summaries(
        self, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """直接读取版本化实验摘要，缺失或损坏时明确失败。"""
        if limit is not None and limit < 1:
            raise ValueError("limit 必须为正整数")
        sql = """
            SELECT experiment_id, strategy_id, summary_version, summary_json
            FROM experiments ORDER BY created_at DESC
        """
        parameters: tuple[object, ...] = ()
        if limit is not None:
            sql += " LIMIT ?"
            parameters = (limit,)
        rows = self._rows(sql, parameters)
        summaries: list[dict[str, Any]] = []
        for row in rows:
            if row["summary_version"] != EXPERIMENT_SUMMARY_VERSION:
                raise RuntimeError(f"Experiment 摘要版本过期: {row['experiment_id']}")
            if not row["summary_json"]:
                raise RuntimeError(f"Experiment 摘要缺失: {row['experiment_id']}")
            summary = json.loads(str(row["summary_json"]))
            if (
                summary["experiment_id"] != row["experiment_id"]
                or summary["strategy_id"] != row["strategy_id"]
            ):
                raise RuntimeError(
                    f"Experiment 摘要归属与索引不一致: {row['experiment_id']}"
                )
            summaries.append(summary)
        return summaries

    def refresh_experiment_summary(self, experiment_id: str) -> None:
        """从冻结合同和 Registry Run 事实重建一项实验摘要。"""
        from qrs.experiment.query.experiment_query import ExperimentQuery
        from qrs.experiment.query.models import ExperimentSummary
        from qrs.strategy.definition.registry import StrategyNotFoundError

        query = ExperimentQuery(self.settings, self)
        try:
            detail = query._experiment_detail(experiment_id)
        except StrategyNotFoundError as exc:
            summary = query.missing_strategy_summary(experiment_id, str(exc))
            contract = read_yaml(
                self.get_experiment_path(experiment_id) / "experiment.yaml"
            )
            detail = None
        else:
            summary = ExperimentSummary.model_validate(
                detail.model_dump(include=set(ExperimentSummary.model_fields))
            )
            contract = {
                "strategy_parameters": detail.strategy_parameters,
                "data": detail.data,
                "group": detail.group,
                "tags": detail.tags,
            }
        payload = json.dumps(
            summary.model_dump(mode="json", exclude={"parameters_summary", "symbols"}),
            ensure_ascii=False,
            sort_keys=True,
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE experiments SET summary_version=?, summary_json=?
                WHERE experiment_id=?
                """,
                (EXPERIMENT_SUMMARY_VERSION, payload, experiment_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Registry 中不存在 {experiment_id}")
        self._store_list_projection(
            summary.model_dump(mode="json"), contract, include_trend=True
        )

    def lineage_runs(self) -> list[dict[str, Any]]:
        """只读已完成运行的冻结引用，不把完整参数和账户信息传给网页。"""
        return self._rows("""
            SELECT runs.experiment_id, runs.run_id, runs.strategy_id,
              experiments.name AS experiment_name,
              json_extract(
                runs.record_json,
                '$.resolved_config.strategy_parameters.frequency') AS frequency,
              json_extract(
                runs.record_json,
                '$.resolved_config.mode') AS mode,
              json_extract(
                runs.record_json,
                '$.resolved_config.strategy_parameters.factor_values_refs') AS refs,
              json_extract(
                runs.record_json,
                '$.resolved_config.research_specification.factors') AS factors,
              json_extract(runs.record_json,
                '$.resolved_config.research_specification.combinations') AS combinations
            FROM runs JOIN experiments ON experiments.experiment_id = runs.experiment_id
            WHERE runs.status='completed' ORDER BY runs.created_at DESC
        """)

    def list_runs(
        self, experiment_id: str | None = None, *, include_record: bool = False
    ) -> list[dict[str, Any]]:
        """返回全部或指定实验 Runs，详情构建可显式读取完整查询投影。"""
        if experiment_id is None:
            rows = self._rows("SELECT * FROM runs ORDER BY created_at DESC")
        else:
            rows = self._rows(
                "SELECT * FROM runs WHERE experiment_id=? ORDER BY created_at DESC",
                (experiment_id,),
            )
        for row in rows:
            row["metrics"] = (
                json.loads(row.pop("metrics_json")) if row["metrics_json"] else None
            )
            record_json = row.pop("record_json")
            if include_record:
                if record_json is None:
                    raise RuntimeError(f"Registry 缺少 Run 检索记录: {row['run_id']}")
                record = RunRecord.model_validate(json.loads(record_json))
                if any(
                    getattr(record, key) != row[key]
                    for key in ("run_id", "experiment_id", "strategy_id")
                ):
                    raise RuntimeError(f"Run 检索记录与索引归属不一致: {row['run_id']}")
                row["record"] = record.model_dump(mode="json")
        return rows

    def get_experiment_path(self, experiment_id: str) -> Path:
        """按 ID 返回冻结实验目录。"""
        return self._single_path("experiments", "experiment_id", experiment_id)

    def get_run_path(self, run_id: str) -> Path:
        """按 ID 返回 Run 目录。"""
        return self._single_path("runs", "run_id", run_id)

    def get_run_record(self, run_id: str) -> RunRecord:
        """查询已登记的执行进度，不读取仍在组装的结果文件。"""
        rows = self._rows("SELECT record_json FROM runs WHERE run_id=?", (run_id,))
        if len(rows) != 1:
            raise KeyError(f"Registry 中不存在 {run_id}")
        record = RunRecord.model_validate_json(rows[0]["record_json"])
        if record.run_id != run_id:
            raise ValueError(f"Registry Run 记录身份不一致: {run_id}")
        return record

    def _single_path(self, table: str, key: str, value: str) -> Path:
        """执行受内部常量约束的单行路径查询。"""
        if (table, key) not in {("experiments", "experiment_id"), ("runs", "run_id")}:
            raise ValueError("非法 Registry 查询")
        rows = self._rows(f"SELECT path FROM {table} WHERE {key}=?", (value,))
        if len(rows) != 1:
            raise KeyError(f"Registry 中不存在 {value}")
        return Path(rows[0]["path"])


def derive_experiment_status(statuses: list[str]) -> str:
    """依据 Architecture 中的优先级推导 Experiment 状态。"""
    if not statuses:
        return "registered"
    if any(status in {"pending", "running"} for status in statuses):
        return "running"
    completed = sum(status == "completed" for status in statuses)
    if completed == len(statuses):
        return "completed"
    if completed:
        return "partial"
    return "failed"
