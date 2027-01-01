"""保存数据流水线定义、单次执行与独立调度心跳，工件与原始失败证据保持只读。

写入使用 SQLite 事务与预写日志；成功只归档同源同范围的失败索引，
不修改历史行情、冻结请求或已有审计文件。只读查询不初始化数据库。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qrs.config import Settings

# 调度、目录和手工作业共用当前视图。已拒收的手工批次仍是失败，不能记成成功替代。
ACTIVE_RUN = """state<>'superseded' AND (
    pipeline_id IS NOT NULL OR state<>'failed'
    OR json_extract(metadata_json,'$.archived_at') IS NULL
)"""

# 调度与人工补发都须有同源、同数据集、精确运行和版本的核销记录。
RESOLVED_DAY = """
    f.pipeline_id IS NOT NULL AND f.state='superseded' AND done.state='succeeded'
    AND done.source_id=f.source_id AND done.dataset_key=f.dataset_key
    AND (done.pipeline_id=f.pipeline_id OR
         (done.pipeline_id IS NULL AND done.trigger='manual'))
    AND done.run_id=json_extract(f.metadata_json,'$.resolved_by')
    AND done.published_revision=json_extract(f.metadata_json,'$.resolved_revision')
"""


def timestamp() -> str:
    """生成带时区且可稳定排序的 UTC 时间。"""
    return datetime.now(UTC).isoformat()


class DataOpsStore:
    """三张正交表分别保存定义、执行与进程心跳。"""

    def __init__(self, settings: Settings, *, initialize: bool = True) -> None:
        """绑定独立数据运维索引，读取端可显式禁止任何初始化写入。"""
        self.settings = settings
        self.path = settings.storage_root / "data_ops.db"
        if initialize:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.connect() as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS data_pipelines (
                        pipeline_id TEXT PRIMARY KEY, label TEXT NOT NULL,
                        dataset_key TEXT NOT NULL, kind TEXT NOT NULL,
                        calendar TEXT NOT NULL, source_id TEXT NOT NULL,
                        schedule_rule TEXT NOT NULL, enabled INTEGER NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS data_runs (
                        run_id TEXT PRIMARY KEY, pipeline_id TEXT,
                        dataset_key TEXT NOT NULL, trigger TEXT NOT NULL,
                        source_id TEXT NOT NULL, target_date TEXT,
                        state TEXT NOT NULL CHECK(state IN
                            ('running','succeeded','failed','superseded')),
                        error_code TEXT, error_summary TEXT, evidence_path TEXT,
                        published_revision TEXT, next_retry_at TEXT,
                        started_at TEXT NOT NULL, finished_at TEXT,
                        metadata_json TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE INDEX IF NOT EXISTS idx_data_runs_dataset_started
                        ON data_runs(dataset_key,started_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_data_runs_pipeline_started
                        ON data_runs(pipeline_id,started_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_data_runs_feed_started
                        ON data_runs(json_extract(metadata_json,'$.feed_id'),
                            started_at DESC);
                    CREATE TABLE IF NOT EXISTS data_dependency_waits (
                        pipeline_id TEXT PRIMARY KEY, target_date TEXT NOT NULL,
                        state TEXT NOT NULL, waiting_since TEXT NOT NULL,
                        deadline_at TEXT NOT NULL, missing_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS scheduler_heartbeats (
                        scheduler_id TEXT PRIMARY KEY, pid INTEGER NOT NULL,
                        started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('running','stopped'))
                    );
                    CREATE TABLE IF NOT EXISTS source_decisions (
                        decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        feed_id TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
                            ('active','deprecated','suspended','retired')),
                        reason TEXT NOT NULL, evidence TEXT NOT NULL,
                        decided_by TEXT NOT NULL, effective_at TEXT NOT NULL,
                        recorded_at TEXT NOT NULL
                    );
                """)
                if "process_instance" not in {
                    r[1]
                    for r in connection.execute(
                        "PRAGMA table_info(scheduler_heartbeats)"
                    )
                }:
                    connection.execute(
                        "ALTER TABLE scheduler_heartbeats ADD COLUMN "
                        "process_instance TEXT"
                    )

    def source_decision(self, feed_id: str) -> dict | None:
        """读取当前已生效的维护决定；旧库无此表时保留原配置行为。"""
        if not self.path.exists():
            return None
        with self.connect(readonly=True) as connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='source_decisions'"
            ).fetchone():
                return None
            row = connection.execute(
                "SELECT * FROM source_decisions WHERE feed_id=? AND effective_at<=? "
                "ORDER BY effective_at DESC,decision_id DESC LIMIT 1",
                (feed_id, timestamp()),
            ).fetchone()
            return dict(row) if row else None

    def record_source_decision(
        self, feed_id, state, *, reason, evidence, decided_by, effective_at
    ):
        """追加维护者的具体能力决定；历史决定及采集失败保持原样。"""
        from qrs.data.assets.feeds import get_feed
        from qrs.storage.locking import exclusive_lock

        get_feed(feed_id, self.settings)
        if state not in {"active", "deprecated", "suspended", "retired"}:
            raise ValueError("来源维护状态无效")
        if not all(value.strip() for value in (reason, evidence, decided_by)):
            raise ValueError("维护决定须记录原因、证据和决定人")
        at = datetime.fromisoformat(effective_at)
        if at.tzinfo is None:
            raise ValueError("维护决定生效时间须含时区")
        lock = self.settings.storage_root / "data_feeds" / feed_id / "lifecycle.lock"
        with exclusive_lock(lock, wait=True), self.connect() as connection:
            connection.execute(
                "INSERT INTO source_decisions(feed_id,state,reason,evidence,"
                "decided_by,effective_at,recorded_at) VALUES(?,?,?,?,?,?,?)",
                (
                    feed_id,
                    state,
                    reason,
                    evidence,
                    decided_by,
                    at.astimezone(UTC).isoformat(),
                    timestamp(),
                ),
            )

    @contextmanager
    def connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        """短事务退出即释放连接，查询以只读方式打开已存在数据库。"""
        connection = sqlite3.connect(
            f"file:{self.path}?mode=ro" if readonly else self.path,
            uri=readonly,
            timeout=30,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def pipelines(self) -> list[dict[str, Any]]:
        """按稳定身份读取已配置流水线，不创造缺失配置。"""
        if not self.path.exists():
            return []
        with self.connect(readonly=True) as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM data_pipelines ORDER BY pipeline_id"
                )
            ]

    def configure(
        self,
        definition: dict[str, Any],
        *,
        expected_source_id: str | None = None,
    ) -> None:
        """原子登记显式来源和日历，来源变更不改写既有运行身份。"""
        values = {**definition, "updated_at": timestamp()}
        with self.connect() as connection:
            if expected_source_id is not None:
                cursor = connection.execute(
                    "UPDATE data_pipelines SET label=:label,dataset_key=:dataset_key,"
                    "kind=:kind,calendar=:calendar,source_id=:source_id,"
                    "schedule_rule=:schedule_rule,enabled=:enabled,"
                    "updated_at=:updated_at "
                    "WHERE pipeline_id=:pipeline_id AND source_id=:expected_source_id",
                    {**values, "expected_source_id": expected_source_id},
                )
                if cursor.rowcount != 1:
                    raise ValueError("任务执行期间来源配置发生变化，禁止覆盖新配置")
                return
            connection.execute(
                """
                INSERT INTO data_pipelines VALUES (
                    :pipeline_id,:label,:dataset_key,:kind,:calendar,:source_id,
                    :schedule_rule,:enabled,:updated_at
                ) ON CONFLICT(pipeline_id) DO UPDATE SET
                    label=excluded.label,dataset_key=excluded.dataset_key,
                    kind=excluded.kind,calendar=excluded.calendar,
                    source_id=excluded.source_id,schedule_rule=excluded.schedule_rule,
                    enabled=excluded.enabled,updated_at=excluded.updated_at
            """,
                values,
            )

    def record_run_start(
        self,
        run_id: str,
        dataset_key: str,
        *,
        pipeline_id: str | None,
        source_id: str,
        trigger: str,
        target_date: str | None,
        started_at: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """在执行前提交独立记录，重复身份只允许保持同一冻结请求。"""
        if trigger not in {"scheduled", "manual"}:
            raise ValueError("数据触发方式必须为 scheduled 或 manual")
        from qrs.data.assets.access import authorization_scope, run_access_key

        metadata = dict(metadata or {})
        key = run_access_key(dataset_key, source_id, pipeline_id, metadata)
        metadata["authorization_scope"] = authorization_scope(self.settings, key)
        process = Path(f"/proc/{os.getpid()}/stat")
        owner = {
            "owner_pid": os.getpid(),
            "owner_start_ticks": process.read_text().split()[21]
            if process.exists()
            else None,
        }
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT * FROM data_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if previous:
                if (
                    previous["dataset_key"],
                    previous["pipeline_id"],
                    previous["source_id"],
                ) != (dataset_key, pipeline_id, source_id):
                    raise ValueError("数据运行身份与原冻结输入不一致")
                return
            if (
                pipeline_id is not None
                and connection.execute(
                    "SELECT run_id FROM data_runs WHERE pipeline_id=? "
                    "AND state='running' LIMIT 1",
                    (pipeline_id,),
                ).fetchone()
            ):
                raise ValueError("同一流水线已有未结束的运行")
            connection.execute(
                """
                INSERT INTO data_runs (
                    run_id,pipeline_id,dataset_key,trigger,source_id,target_date,
                    state,started_at,metadata_json
                ) VALUES (?,?,?,?,?,?,'running',?,?)
            """,
                (
                    run_id,
                    pipeline_id,
                    dataset_key,
                    trigger,
                    source_id,
                    target_date,
                    started_at or timestamp(),
                    json.dumps({**owner, **(metadata or {})}, ensure_ascii=False),
                ),
            )

    def unresolved(self, pipeline_id=None, source_id=None):
        """独立于最近运行列表，逐目标日读取同一来源未解除的维护失败。"""
        if not self.path.is_file():
            return []
        with self.connect(readonly=True) as db:
            from qrs.data.assets.access import install_run_visibility

            visible = install_run_visibility(db, self.settings)
            return [
                dict(row)
                for row in db.execute(
                    f"""
                SELECT * FROM (
                    SELECT pipeline_id,source_id,dataset_key,target_date,
                        run_id,error_code,error_summary,
                        finished_at, next_retry_at,
                        COUNT(*) OVER scope attempts,
                        MIN(started_at) OVER scope first_at,
                        ROW_NUMBER() OVER (scope ORDER BY started_at DESC,run_id DESC) n
                    FROM data_runs WHERE pipeline_id IS NOT NULL
                        AND state='failed' AND {visible}
                        AND (? IS NULL OR pipeline_id=?) AND (? IS NULL OR source_id=?)
                    WINDOW scope AS (PARTITION BY pipeline_id,source_id,
                        dataset_key,target_date,error_code)
                ) WHERE n=1 ORDER BY target_date,first_at
            """,
                    (pipeline_id, pipeline_id, source_id, source_id),
                )
            ]

    def publication(self, pipeline, target):
        """读取目标日的直接发布或已核验补发。保持实际触发来源和时间。"""
        from qrs.data.assets.access import install_run_visibility

        with self.connect(readonly=True) as db:
            visible = install_run_visibility(db, self.settings)
            row = db.execute(
                f"""
                WITH eligible AS (SELECT * FROM data_runs
                    WHERE dataset_key=:dataset_key AND source_id=:source_id
                        AND {visible})
                SELECT finished_at,published_revision,started_at,trigger FROM eligible
                WHERE pipeline_id=:pipeline_id AND target_date=:target
                    AND state='succeeded'
                UNION ALL
                SELECT done.finished_at,done.published_revision,done.started_at,
                       done.trigger
                FROM eligible f JOIN eligible done ON {RESOLVED_DAY}
                WHERE f.pipeline_id=:pipeline_id AND f.target_date=:target
                ORDER BY finished_at DESC LIMIT 1
                """,
                {**pipeline, "target": target},
            ).fetchone()
            return dict(row) if row else None

    def resolved_failures(self):
        """从同一可见来源、范围和发布版本重建逐日处理历史。"""
        from qrs.data.assets.access import install_run_visibility

        with self.connect(readonly=True) as db:
            visible = install_run_visibility(db, self.settings)
            return [
                dict(row)
                for row in db.execute(f"""
                WITH eligible AS (SELECT * FROM data_runs WHERE {visible})
                SELECT f.pipeline_id,f.source_id,f.dataset_key,
                    f.target_date,f.error_code,
                    min(f.started_at) first_at,done.finished_at,done.published_revision
                FROM eligible f JOIN eligible done ON {RESOLVED_DAY}
                GROUP BY f.pipeline_id,f.source_id,f.dataset_key,
                    f.target_date,f.error_code,done.run_id
                ORDER BY done.finished_at DESC""")
            ]

    def resolved_failures_since(self, pipeline, source, dataset, since):
        """只取与尚存故障在时间上重叠的已结案批次，供概览判断影响范围缩小。"""
        from qrs.data.assets.access import install_run_visibility

        with self.connect(readonly=True) as db:
            visible = install_run_visibility(db, self.settings)
            return [
                dict(row)
                for row in db.execute(
                    f"""
                WITH eligible AS (SELECT * FROM data_runs
                    WHERE source_id=? AND dataset_key=? AND {visible})
                SELECT f.target_date, f.error_code, MIN(f.started_at) first_at,
                       done.started_at resolved_at
                FROM eligible f JOIN eligible done ON {RESOLVED_DAY}
                WHERE f.pipeline_id=? AND done.started_at>=?
                GROUP BY f.target_date, f.error_code, done.run_id
                ORDER BY done.started_at
                """,
                    (source, dataset, pipeline, since),
                )
            ]

    def record_run_success(
        self,
        run_id: str,
        revision: str,
        *,
        finished_at: str | None = None,
        covered_dates: set[str] | None = None,
    ) -> None:
        """同一事务提交成功并归档同数据集更早失败，保留其原始错误与取证。"""
        with self.connect() as connection:
            current = connection.execute(
                "SELECT * FROM data_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if current is None:
                raise KeyError("数据运行未登记")
            if current["state"] == "succeeded":
                if current["published_revision"] != revision:
                    raise ValueError("同一成功运行不能更换已发布版本")
                return
            if current["state"] != "running":
                raise ValueError("已结束的数据运行不能改写为成功")
            connection.execute(
                """
                UPDATE data_runs SET state='succeeded',published_revision=?,
                    finished_at=?,next_retry_at=NULL WHERE run_id=?
            """,
                (revision, finished_at or timestamp(), run_id),
            )
            if current["pipeline_id"] is not None:
                dates = (
                    covered_dates
                    if covered_dates is not None
                    else {current["target_date"]}
                )
                if covered_dates is not None:
                    connection.execute(
                        "UPDATE data_runs SET metadata_json=json_set(metadata_json,"
                        "'$.covered_dates', json(?)) WHERE run_id=?",
                        (json.dumps(sorted(dates)), run_id),
                    )
                self._resolve_days(connection, current, dates, revision)
                return
            self._resolve_manual(connection, current, revision)

    @staticmethod
    def _resolve_days(connection, current, dates, revision):
        """只按已核验的同源目标日结案，保留失败时的错误和取证。"""
        connection.executemany(
            """
            UPDATE data_runs SET state='superseded',
                metadata_json=json_set(metadata_json,'$.resolved_by',?,
                    '$.resolved_revision',?)
            WHERE dataset_key=? AND finished_at<=? AND state='failed'
            AND pipeline_id=? AND source_id=? AND target_date=?
            """,
            [
                (
                    current["run_id"],
                    revision,
                    current["dataset_key"],
                    current["started_at"],
                    current["pipeline_id"],
                    current["source_id"],
                    day,
                )
                for day in dates
            ],
        )

    @staticmethod
    def _resolve_manual(connection, current, revision):
        """采集按完整请求摘要，合并按标的与时段。缺少范围证据时不归档。"""
        metadata = json.loads(current["metadata_json"])
        digest = metadata.get("request_hash")
        scope = metadata.get("scope")
        if not digest and not scope:
            return
        connection.execute(
            """
            UPDATE data_runs SET state='superseded',
                metadata_json=json_set(metadata_json,'$.resolved_by',?,
                    '$.resolved_revision',?)
            WHERE dataset_key=? AND finished_at<=? AND state='failed'
            AND pipeline_id IS NULL AND source_id=?
            AND json_extract(metadata_json,'$.archived_at') IS NULL
            AND (json_extract(metadata_json,'$.request_hash')=?
                OR (json_extract(metadata_json,'$.request_hash') IS NULL
                    AND json_extract(metadata_json,'$.scope')=json(?)))
            """,
            (
                current["run_id"],
                revision,
                current["dataset_key"],
                current["started_at"],
                current["source_id"],
                digest or None,
                json.dumps(scope) if scope and not digest else None,
            ),
        )

    def resolve_feed_day(self, run_id: str, feed_id: str, revision: str, target: str):
        """已核验日线补发后，用真实合并回执归档同源同日失败，不伪造调度成功。"""
        run = self.run(run_id)
        if (
            run["state"] != "succeeded"
            or run["pipeline_id"] is not None
            or run["dataset_key"] != "feed:" + feed_id
            or run["published_revision"] != revision
        ):
            raise ValueError("标准源补发与合并回执不一致")
        with self.connect() as connection:
            self._resolve_days(
                connection, {**run, "pipeline_id": feed_id}, {target}, revision
            )

    def archive_manual_failure(self, run_id: str, reason: str) -> None:
        """按单次运行归档已放弃的手工作业，禁止关闭调度、重试、未完成采集或修订冲突。"""
        if not reason.strip():
            raise ValueError("手工作业归档必须说明处置理由")
        with self.connect() as connection:
            changed = connection.execute(
                """
                UPDATE data_runs SET metadata_json=json_set(metadata_json,
                    '$.archived_at', ?, '$.archive_reason', ?)
                WHERE run_id=? AND state='failed' AND pipeline_id IS NULL
                AND trigger='manual' AND next_retry_at IS NULL
                AND error_code NOT IN (
                    'HISTORICAL_REVISION_CONFLICT', 'ACQUISITION_INCOMPLETE'
                )
                AND json_extract(metadata_json,'$.archived_at') IS NULL
                """,
                (timestamp(), reason.strip(), run_id),
            ).rowcount
            if changed != 1:
                raise ValueError("仅允许归档尚未处置的终止手工失败")

    def record_run_failure(
        self,
        run_id: str,
        code: str,
        summary: str,
        *,
        evidence_path: str | None,
        next_retry_at: str | None,
        finished_at: str | None = None,
    ) -> None:
        """提交单次失败及重试时刻，不改变调度器心跳。"""
        with self.connect() as connection:
            changed = connection.execute(
                """
                UPDATE data_runs SET state='failed',error_code=?,error_summary=?,
                    evidence_path=?,next_retry_at=?,finished_at=? WHERE run_id=?
                    AND state IN ('running','failed')
            """,
                (
                    code,
                    summary,
                    evidence_path,
                    next_retry_at,
                    finished_at or timestamp(),
                    run_id,
                ),
            ).rowcount
            if changed != 1:
                raise ValueError("数据运行不存在或已经结束，不能覆盖其结果")

    def heartbeat(self, pid: int, started_at: str, *, stopped: bool = False) -> None:
        """独立保存调度器心跳，任何抓取失败均不能把它改为停止。"""
        from qrs.ops.query import process_identity

        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO scheduler_heartbeats VALUES ('data',?,?,?,?,?)
                ON CONFLICT(scheduler_id) DO UPDATE SET pid=excluded.pid,
                    started_at=excluded.started_at,heartbeat_at=excluded.heartbeat_at,
                    process_instance=excluded.process_instance,
                    status=excluded.status
            """,
                (
                    pid,
                    started_at,
                    timestamp(),
                    "stopped" if stopped else "running",
                    process_identity(pid),
                ),
            )

    def latest(
        self, pipeline_id: str, source_id: str | None = None
    ) -> dict[str, Any] | None:
        """读取一条流水线最后的真实尝试，成功与失败均保留。"""
        with self.connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT * FROM data_runs WHERE pipeline_id=? "
                "AND (? IS NULL OR source_id=?) "
                "ORDER BY started_at DESC,run_id DESC LIMIT 1",
                (pipeline_id, source_id, source_id),
            ).fetchone()
        return dict(row) if row else None

    def run(self, run_id: str) -> dict[str, Any]:
        """按精确身份读取运行，缺失记录明确报错。"""
        with self.connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT * FROM data_runs WHERE run_id=?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError("数据运行未登记")
        return dict(row)
