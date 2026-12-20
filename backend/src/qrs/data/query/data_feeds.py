"""从标准源索引与运维账本生成轻量目录，抽屉按需读取精确版本与有界样本。

列表不扫描原始行情、主体清单或旧任务目录；维护状态继续复用既有单一投影。
历史基线与经过四门禁的合并版本明确区分，资格不会因目录归类自动升级。
"""

from __future__ import annotations

import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_read import preview_feed
from qrs.data.assets.feeds import (
    PIPELINE_FEEDS,
    get_feed,
    pipeline_feed_id,
    workspace_feeds,
)
from qrs.data.pipelines.feed_schedule import schedule_label
from qrs.data.pipelines.ops_store import ACTIVE_RUN, DataOpsStore
from qrs.io import FileIdentity, file_identity, read_json

from .data_operations import DataOperationsQuery, data_run_display_state


@lru_cache(maxsize=128)
def _freshness_summary(path: Path, identity: FileIdentity) -> dict:
    """同一不可变版本只解析一次逐标的新鲜度，目录仅保留四项轻量汇总。"""
    watermarks = read_json(path).get("symbol_freshness", {})
    result = {
        "current": sum(item["status"] == "current" for item in watermarks.values()),
        "deferred": sum(item["status"] == "deferred" for item in watermarks.values()),
        "max_lag_sessions": max(
            (item["lag_sessions"] for item in watermarks.values()), default=None
        ),
        "providers": sorted({item["provider_used"] for item in watermarks.values()}),
    }
    if file_identity(path) != identity:
        raise ValueError("标准源目录版本在读取期间发生变化，请重新查询")
    return result


def _dataset_keys(row):
    """仅数据集引用带有运维键。原始文件按标准源身份关联，不能伪造数据集。"""
    keys = []
    for ref in json.loads(row["source_refs_json"]) if row else []:
        if "source_id" in ref and "dataset_id" in ref:
            keys.append(ref["source_id"] + ":" + ref["dataset_id"])
        elif "dataset_id" in ref:
            raise ValueError("数据集引用缺少来源身份")
    return list(dict.fromkeys(keys))


class DataFeedQuery:
    """复用请求进程的 Registry，仅从写端维护的索引组合目录。"""

    def __init__(self, settings, registry) -> None:
        """保存只读依赖，不初始化标准源或运维数据库。"""
        self.settings, self.registry = settings, registry

    def revisions(self, *, history: bool = False) -> list[dict]:
        """按最新发布时间排序，目录每源一行，标的反查使用完整版本序列。"""
        return self.registry._rows(
            """
            SELECT * FROM (SELECT *,ROW_NUMBER() OVER (
                PARTITION BY feed_id ORDER BY created_at DESC,revision DESC
            ) position FROM feed_revisions WHERE storage_kind='partitioned')
            WHERE position=1 OR ? ORDER BY created_at DESC, revision DESC, feed_id
        """,
            (history,),
        )

    def list(self) -> list[dict]:
        """一次选择每个标准源当前版本，响应不包含主体数组和内部路径。"""
        versions = self.revisions()
        latest = {row["feed_id"]: row for row in versions}
        pipelines = {
            pipeline_feed_id(row["pipeline_id"], row["source_id"]): row
            for row in DataOperationsQuery(self.settings, self.registry).pipelines()[
                "pipelines"
            ]
        }
        attempts = self._attempts()
        result = []
        for definition in workspace_feeds(self.settings):
            row = latest.get(definition.feed_id)
            pipeline = pipelines.get(definition.feed_id)
            attempt = attempts.get("feed:" + definition.feed_id)
            if pipeline:
                if pipeline["last_run"] and pipeline["last_run"]["state"] in {
                    "failed",
                    "running",
                }:
                    attempt = pipeline["last_run"]
                else:
                    attempt = (
                        pipeline["last_run"]
                        if not attempt
                        or (
                            pipeline["last_run"]
                            and pipeline["last_run"]["started_at"]
                            > attempt["started_at"]
                        )
                        else attempt
                    )
            elif row and not attempt:
                keys = _dataset_keys(row)
                if keys:
                    attempt = attempts.get(keys[0])
            state = "idle" if row else "missing"
            if pipeline and pipeline["enabled"]:
                state = {"fresh": "fresh", "lagging": "lagging", "missing": "missing"}[
                    pipeline["freshness"]
                ]
            if attempt and data_run_display_state(attempt) in {
                "failed",
                "running",
                "incomplete",
            }:
                state = data_run_display_state(attempt)
            if row and row["audit_state"] == "failed":
                state = "failed"
            last_summary = (
                attempt.get("error_summary") or attempt["state"] if attempt else None
            )
            merge_summary = json.loads(row["merge_summary_json"]) if row else {}
            manifest_path = Path(row["path"]) / "manifest.json" if row else None
            freshness = (
                deepcopy(
                    _freshness_summary(manifest_path, file_identity(manifest_path))
                )
                if row and row["storage_kind"] == "partitioned"
                else dict(current=0, deferred=0, max_lag_sessions=None, providers=[])
            )
            if merge_summary.get("calendar_gap_count") and (
                not attempt or attempt["state"] == "succeeded"
            ):
                gap_count = merge_summary["calendar_gap_count"]
                last_summary = f"已发布；保留 {gap_count} 个证券交易日缺口"
            result.append(
                {
                    "feed_id": definition.feed_id,
                    "name": definition.name,
                    "provider": definition.provider,
                    "data_kind": definition.data_kind,
                    "frequency": definition.frequency,
                    "update_mode": "scheduled"
                    if pipeline and pipeline["enabled"]
                    else "manual",
                    "schedule": pipeline["schedule_rule"]
                    if pipeline
                    else definition.schedule,
                    "schedule_label": (
                        "未启用"
                        if pipeline and not pipeline["enabled"]
                        else schedule_label(
                            pipeline["schedule_rule"]
                            if pipeline
                            else definition.schedule,
                            definition.scheduling_timezone,
                        )
                    ),
                    "next_run_at": pipeline["next_run_at"] if pipeline else None,
                    "reused_bytes": (
                        pipeline["last_run"].get("reused_bytes")
                        if pipeline
                        and pipeline["last_run"]
                        and pipeline["last_run"].get("reused_bytes") is not None
                        else json.loads(row["merge_summary_json"]).get("reused_bytes")
                        if row
                        else None
                    ),
                    "last_summary": last_summary,
                    "state": state,
                    "symbol_freshness_summary": freshness,
                    "revision": row["revision"] if row else None,
                    "start": row["start"] if row else None,
                    "end_exclusive": row["end_exclusive"] if row else None,
                    "subject_count": row["subject_count"] if row else None,
                    "row_count": row["row_count"] if row else None,
                    "audit_state": row["audit_state"] if row else "pending",
                    "eligibility": row["eligibility"] if row else "none",
                    "storage_kind": row["storage_kind"] if row else None,
                    "updated_at": row["created_at"] if row else None,
                    "last_attempt_at": (
                        attempt.get("finished_at") or attempt["started_at"]
                    )
                    if attempt
                    else None,
                    "last_error": attempt.get("error_summary") if attempt else None,
                    "next_retry_at": attempt.get("next_retry_at")
                    if pipeline and attempt is pipeline["last_run"] and attempt
                    else None,
                    "scheduler_status": pipeline["scheduler_status"]
                    if pipeline
                    else None,
                }
            )
        return result

    def _attempts(self) -> dict:
        """以一次 SQL 取得各数据键当前运行，已替代失败不进入当前异常。"""
        store = DataOpsStore(self.settings, initialize=False)
        if not store.path.exists():
            return {}
        with store.connect(readonly=True) as connection:
            rows = connection.execute(f"""
                WITH candidates AS (
                    SELECT *,COALESCE('feed:'||
                        json_extract(metadata_json,'$.feed_id'),dataset_key) feed_key
                    FROM data_runs WHERE {ACTIVE_RUN}
                )
                SELECT * FROM (SELECT *,ROW_NUMBER() OVER (
                    PARTITION BY feed_key
                    ORDER BY started_at DESC,run_id DESC
                ) position FROM candidates) WHERE position=1
            """).fetchall()
        return {row["feed_key"]: dict(row) for row in rows}

    def detail(
        self,
        feed_id: str,
        *,
        revision: str | None = None,
        q: str = "",
        offset: int = 0,
        limit: int = 50,
        symbol: str | None = None,
    ) -> dict:
        """抽屉读取版本历史、近期运行、分页主体和十行样本，不接受文件路径。"""
        definition = get_feed(feed_id, self.settings)
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("主体分页范围无效")
        summaries = self.list()
        summary = next(row for row in summaries if row["feed_id"] == feed_id)
        current_definition = definition.model_dump(mode="json") | {
            "update_mode": summary["update_mode"],
            "schedule": summary["schedule"],
        }
        if summary["revision"] is None:
            return {
                "definition": current_definition,
                "current": summary,
                "versions": [],
                "runs": self._runs(feed_id, None),
                "subjects": {"items": [], "total": 0, "offset": offset, "limit": limit},
                "sample": [],
            }
        row = feed_version(self.registry, feed_id, revision)
        manifest = read_json(Path(row["path"]) / "manifest.json")
        subjects = manifest["symbols"]
        subjects = sorted(
            value for value in subjects if q.casefold() in value.casefold()
        )
        if symbol and symbol not in manifest["symbols"]:
            raise ValueError("指定版本不含该主体")
        versions = self.registry._rows(
            "SELECT revision,parent_revision,start,end_exclusive,subject_count,"
            "row_count,audit_state,eligibility,merge_summary_json,created_at,"
            "storage_kind FROM feed_revisions WHERE feed_id=? "
            "AND storage_kind='partitioned' "
            "ORDER BY created_at DESC,revision DESC",
            (feed_id,),
        )
        for version in versions:
            version["merge_summary"] = json.loads(version.pop("merge_summary_json"))
        chosen = symbol or (subjects[0] if subjects else None)
        sample = (
            preview_feed(self.registry, row, chosen)
            if row["audit_state"] == "passed"
            else []
        )
        return {
            "definition": current_definition,
            "current": summary,
            "selected_revision": row["revision"],
            "validation": {
                "contract": manifest["contract"]["feed_id"],
                "overlap_rows": manifest["merge_summary"]["overlap_rows"],
                "changed_rows": manifest["merge_summary"]["changed_rows"],
                "calendar_gap_count": manifest["merge_summary"].get(
                    "calendar_gap_count", 0
                ),
                "audit_state": manifest["audit_state"],
                "digest": row["manifest_sha256"],
            },
            "selected_storage_kind": row["storage_kind"],
            "versions": versions,
            "runs": self._runs(feed_id, row),
            "subjects": {
                "items": subjects[offset : offset + limit],
                "total": len(subjects),
                "offset": offset,
                "limit": limit,
            },
            "sample": sample,
            "symbol_freshness": {
                key: value
                for key, value in manifest.get("symbol_freshness", {}).items()
                if key in subjects[offset : offset + limit]
            },
        }

    def _runs(self, feed_id: str, row: dict | None) -> list[dict]:
        """最近二十次合并和维护共用同一运维账本，并保留历史失败原因。"""
        store = DataOpsStore(self.settings, initialize=False)
        if not store.path.exists():
            return []
        keys = ["feed:" + feed_id, *_dataset_keys(row)]
        pipeline_id = next(
            (key for key, value in PIPELINE_FEEDS.items() if value == feed_id), None
        )
        marks = ",".join("?" for _ in keys)
        with store.connect(readonly=True) as connection:
            rows = connection.execute(
                "SELECT run_id,state,error_code,error_summary,next_retry_at,"
                "started_at,finished_at,published_revision FROM data_runs "
                "WHERE (dataset_key IN ("
                + marks
                + ") OR pipeline_id=? OR json_extract(metadata_json,'$.feed_id')=?) "
                "AND (source_id=? OR json_extract(metadata_json,'$.feed_id')=?) "
                "ORDER BY started_at DESC,run_id DESC LIMIT 20",
                (
                    *keys,
                    pipeline_id,
                    feed_id,
                    get_feed(feed_id, self.settings).provider,
                    feed_id,
                ),
            ).fetchall()
        return [
            dict(value) | {"display_state": data_run_display_state(dict(value))}
            for value in rows
        ]
