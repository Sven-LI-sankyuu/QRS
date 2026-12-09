"""只读发现历史获取与维护事实，幂等导入新的数据运维账本，不修改来源目录。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.data.assets.market_watch import MARKETS
from qrs.data.pipelines.market_watch import maintenance_root
from qrs.data.quality.error_classifier import classify_data_error
from qrs.io import read_json

from .acquisition_status import acquisition_status
from .ops_store import DataOpsStore
from .pipeline_catalog import ensure_pipelines


def import_history(settings: Settings) -> dict[str, int]:
    """显式迁移时扫描一次冻结获取尝试和已登记成功版本，按时间导入。"""
    store = DataOpsStore(settings)
    ensure_pipelines(store)
    registry = DataIndex(settings)
    records: list[dict[str, Any]] = []
    attempts = sorted(
        settings.data_sources_root.glob("*/datasets/*/.staging/*/progress.json")
    )
    for path in attempts:
        state = acquisition_status(path.parent)
        if state["last_failure"]:
            failure = state["last_failure"]
            records.append(
                {
                    "run_id": "import:"
                    + ":".join(
                        state[key] for key in ("source_id", "dataset_id", "revision")
                    ),
                    "dataset_key": state["source_id"] + ":" + state["dataset_id"],
                    "source_id": state["source_id"],
                    "pipeline_id": None,
                    "started_at": state["created_at"],
                    "finished_at": failure["at"],
                    "error": failure["error"],
                    "revision": None,
                    "evidence": str(
                        (path.parent / "failure.json").relative_to(
                            settings.storage_root
                        )
                    ),
                }
            )
    for row in registry.list_datasets():
        if row["status"] != "passed":
            continue
        records.append(
            {
                "run_id": "published:"
                + ":".join(row[key] for key in ("source_id", "dataset_id", "revision")),
                "dataset_key": row["source_id"] + ":" + row["dataset_id"],
                "source_id": row["source_id"],
                "pipeline_id": None,
                "started_at": row["created_at"],
                "finished_at": row["created_at"],
                "error": None,
                "revision": row["revision"],
                "evidence": str(
                    (Path(row["path"]) / "manifest.json").relative_to(
                        settings.storage_root
                    )
                ),
            }
        )
    old_status = {
        "benchmark": settings.storage_root / "benchmark_maintenance/service-status.json"
    }
    old_status.update(
        {
            market.value: maintenance_root(settings, market) / "service-status.json"
            for market in MARKETS
        }
    )
    pipelines = {item["pipeline_id"]: item for item in store.pipelines()}
    for pipeline_id, path in old_status.items():
        if not path.exists():
            continue
        state = read_json(path)
        if state.get("state") != "failed":
            continue
        at = state.get("last_attempt_at") or state["updated_at"]
        records.append(
            {
                "run_id": "legacy-maintenance:" + pipeline_id + ":" + at,
                "dataset_key": pipelines[pipeline_id]["dataset_key"],
                "source_id": "yahoo_finance",
                "pipeline_id": pipeline_id,
                "started_at": at,
                "finished_at": state["updated_at"],
                "error": state.get("message")
                or state.get("error_type")
                or "旧维护任务失败",
                "revision": None,
                "evidence": str(path.relative_to(settings.storage_root)),
            }
        )
    imported = 0
    for item in sorted(records, key=lambda item: (item["started_at"], item["run_id"])):
        try:
            store.run(item["run_id"])
        except KeyError:
            pass
        else:
            if item["error"]:
                failure = classify_data_error(item["error"])
                with store.connect() as connection:
                    connection.execute(
                        "UPDATE data_runs SET error_code=?,error_summary=? "
                        "WHERE run_id=?",
                        (failure.code, failure.summary, item["run_id"]),
                    )
            continue
        if item["revision"]:
            with store.connect(readonly=True) as connection:
                existing = connection.execute(
                    "SELECT run_id FROM data_runs WHERE dataset_key=? "
                    "AND published_revision=? LIMIT 1",
                    (item["dataset_key"], item["revision"]),
                ).fetchone()
            if existing:
                continue
        store.record_run_start(
            item["run_id"],
            item["dataset_key"],
            pipeline_id=item["pipeline_id"],
            source_id=item["source_id"],
            trigger="scheduled" if item["pipeline_id"] else "manual",
            target_date=None,
            started_at=item["started_at"],
            metadata={"imported": True},
        )
        if item["error"]:
            failure = classify_data_error(item["error"])
            store.record_run_failure(
                item["run_id"],
                failure.code,
                failure.summary,
                evidence_path=item["evidence"],
                next_retry_at=None,
                finished_at=item["finished_at"],
            )
        else:
            store.record_run_success(
                item["run_id"], item["revision"], finished_at=item["finished_at"]
            )
        imported += 1
    return {"imported": imported, "source_records": len(records)}
