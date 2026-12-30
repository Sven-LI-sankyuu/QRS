"""从标准源索引与运维账本生成轻量目录，抽屉按需读取精确版本与有界样本。

列表不扫描原始行情、主体清单或旧任务目录；维护状态继续复用既有单一投影。
历史基线与经过四门禁的合并版本明确区分，资格不会因目录归类自动升级。
"""

from __future__ import annotations

import json
from copy import deepcopy

from qrs.data.assets.feed_evidence import feed_manifest, read_operation, read_projection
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

from .data_operations import DataOperationsQuery, data_run_display_state


def _freshness_summary(watermarks) -> dict:
    """同一不可变版本只解析一次逐标的新鲜度，目录仅保留四项轻量汇总。"""
    result = {
        "current": sum(item["status"] == "current" for item in watermarks.values()),
        "deferred": sum(item["status"] == "deferred" for item in watermarks.values()),
        "max_lag_sessions": max(
            (item["lag_sessions"] for item in watermarks.values()), default=None
        ),
        "providers": sorted({item["provider_used"] for item in watermarks.values()}),
    }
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

    @read_operation
    def revisions(
        self,
        *,
        history: bool = False,
        feed_id: str | None = None,
        symbol=None,
        coverage=False,
    ) -> list[dict]:
        """按最新发布时间排序，目录每源一行，标的反查使用完整版本序列。"""
        from qrs.data.assets.access import access_rule
        from qrs.data.assets.feed_index import visible_feed_revisions

        definitions = (
            (get_feed(feed_id, self.settings),)
            if feed_id is not None
            else workspace_feeds(self.settings)
        )
        if not history:
            from qrs.data.assets.feed_index import assert_index_current

            for definition in definitions:
                assert_index_current(self.registry, definition.feed_id)
        has_scope = any(
            row["name"] == "authorization_scope"
            for row in self.registry._rows("PRAGMA table_info(feed_revisions)")
        )
        from qrs.data.assets.feed_index import visible_selection

        condition, parameters = visible_selection(
            self.settings,
            [
                item.feed_id
                for item in definitions
                if symbol is None
                or access_rule(self.settings, item.feed_id).symbols is None
                or symbol in access_rule(self.settings, item.feed_id).symbols
            ],
            has_scope=has_scope,
        )

        selected = " AND feed_id=?" if feed_id is not None else ""
        if symbol is not None:
            has_subjects = self.registry._rows(
                "SELECT name FROM sqlite_master WHERE name='feed_subjects'"
            )
            if not has_subjects and not self.registry._rows(
                "SELECT 1 FROM feed_revisions WHERE storage_kind='partitioned' "
                f"AND ({condition}) LIMIT 1",
                parameters,
            ):
                return []
            if not has_subjects or self.registry._rows(
                "SELECT 1 FROM feed_revisions WHERE storage_kind='partitioned' "
                f"AND ({condition}) "
                "AND NOT EXISTS (SELECT 1 FROM feed_subjects s "
                "WHERE s.feed_id=feed_revisions.feed_id "
                "AND s.revision=feed_revisions.revision AND s.symbol='') "
                "LIMIT 1",
                parameters,
            ):
                raise ValueError(
                    "FEED_SUBJECT_INDEX_REQUIRED：请执行 "
                    "qrs data import-feeds --subjects-only"
                )
            selected += (
                " AND EXISTS (SELECT 1 FROM feed_subjects s "
                "WHERE s.feed_id=feed_revisions.feed_id "
                "AND s.revision=feed_revisions.revision AND s.symbol=?)"
            )
        rows = self.registry._rows(
            f"""
            SELECT * FROM (SELECT *,ROW_NUMBER() OVER (
                PARTITION BY feed_id ORDER BY created_at DESC,revision DESC
            ) position FROM feed_revisions WHERE storage_kind='partitioned'
            {selected} AND ({condition}))
            WHERE position=1 OR ?
            ORDER BY created_at DESC, revision DESC, feed_id
        """,
            (
                *([feed_id] if feed_id is not None else []),
                *([symbol] if symbol is not None else []),
                *parameters,
                history or not has_scope,
            ),
        )
        rows = visible_feed_revisions(self.registry, rows, coverage=coverage)
        if symbol is not None:
            rows = [
                row
                for row in rows
                if access_rule(self.settings, row["feed_id"]).symbols is None
                or symbol in access_rule(self.settings, row["feed_id"]).symbols
            ]
        if history:
            return rows
        latest = {}
        for row in rows:
            latest.setdefault(row["feed_id"], row)
        return list(latest.values())

    @read_projection
    def list(self, *, feed_id: str | None = None) -> list[dict]:
        """一次选择每个标准源当前版本，响应不包含主体数组和内部路径。"""
        versions = self.revisions(feed_id=feed_id)
        latest = {row["feed_id"]: row for row in versions}
        pipeline_id = (
            next(
                (key for key, value in PIPELINE_FEEDS.items() if value == feed_id),
                feed_id,
            )
            if feed_id is not None
            else None
        )
        pipelines = {
            pipeline_feed_id(row["pipeline_id"], row["source_id"]): row
            for row in DataOperationsQuery(self.settings, self.registry).pipelines(
                pipeline_id=pipeline_id,
                versions=[row for row in versions if row["audit_state"] == "passed"],
            )["pipelines"]
        }
        attempts = self._attempts(
            feed_id=feed_id, dataset_keys=_dataset_keys(latest.get(feed_id))
        )
        result = []
        definitions = (
            (get_feed(feed_id, self.settings),)
            if feed_id is not None
            else workspace_feeds(self.settings)
        )
        for definition in definitions:
            row = latest.get(definition.feed_id)
            from qrs.data.assets.access import access_rule, manifest_view

            if (
                row
                and access_rule(self.settings, definition.feed_id).symbols is not None
            ):
                scoped = manifest_view(self.settings, feed_manifest(row))
                row = {
                    **row,
                    **{
                        field: scoped[field]
                        for field in (
                            "subject_count",
                            "row_count",
                            "start",
                            "end_exclusive",
                            "eligibility",
                        )
                    },
                }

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
            watermarks = feed_manifest(row).get("symbol_freshness", {}) if row else {}
            allowed = access_rule(self.settings, definition.feed_id).symbols
            if allowed is not None:
                watermarks = {
                    key: value for key, value in watermarks.items() if key in allowed
                }
            freshness = (
                deepcopy(_freshness_summary(watermarks))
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

    def access_issues(self, visible):
        """索引已有版本却无法读取时明确报告授权缺项，避免误报尚未发布。"""
        from qrs.data.assets.access import check_feed_access

        seen = {row["feed_id"] for row in visible}
        rows = self.registry._rows(
            "SELECT * FROM (SELECT *,ROW_NUMBER() OVER ("
            "PARTITION BY feed_id ORDER BY created_at DESC) position "
            "FROM feed_revisions "
            "WHERE storage_kind='partitioned') WHERE position=1"
        )
        issues = set()
        for row in rows:
            if row["feed_id"] in seen:
                continue
            manifest = {
                key: row.get(key) for key in ("authorization_scope", "revision")
            }
            try:
                check_feed_access(
                    self.settings,
                    row["feed_id"],
                    "read",
                    manifest=manifest,
                    dependencies=False,
                )
            except PermissionError:
                code = (
                    "LEGACY_SCOPE_REQUIRED"
                    if manifest.get("authorization_scope") is None
                    else "FEED_READ_RESTRICTED"
                )
                issues.add((row["feed_id"], code))
        return issues

    def _attempts(self, *, feed_id=None, dataset_keys=()) -> dict:
        """以一次 SQL 取得各数据键当前运行，已替代失败不进入当前异常。"""
        store = DataOpsStore(self.settings, initialize=False)
        if not store.path.exists():
            return {}
        condition, parameters = "", ()
        if feed_id is not None:
            keys = ("feed:" + feed_id, *dataset_keys)
            marks = ",".join("?" for _ in keys)
            condition = (
                f" AND (dataset_key IN ({marks}) "
                "OR json_extract(metadata_json,'$.feed_id')=?)"
            )
            parameters = (*keys, feed_id)
        with store.connect(readonly=True) as connection:
            from qrs.data.assets.access import install_run_visibility

            visible = install_run_visibility(connection, self.settings, feed_id=feed_id)
            rows = connection.execute(
                f"""
                WITH candidates AS (
                    SELECT *,COALESCE('feed:'||
                        json_extract(metadata_json,'$.feed_id'),dataset_key) feed_key
                    FROM data_runs WHERE {ACTIVE_RUN} {condition} AND {visible}
                )
                SELECT * FROM (SELECT *,ROW_NUMBER() OVER (
                    PARTITION BY feed_key
                    ORDER BY started_at DESC,run_id DESC
                ) position FROM candidates) WHERE position=1
            """,
                parameters,
            ).fetchall()
        return {row["feed_key"]: dict(row) for row in rows}

    @read_operation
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
        from qrs.data.assets.access import access_rule, manifest_view

        definition = get_feed(feed_id, self.settings)
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("主体分页范围无效")
        summaries = self.list(feed_id=feed_id)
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
        manifest = feed_manifest(row)
        from qrs.data.assets.access import visible_symbols

        subjects = visible_symbols(self.settings, feed_id, manifest)
        subjects = sorted(
            value for value in subjects if q.casefold() in value.casefold()
        )
        if symbol and symbol not in subjects:
            from qrs.data.assets.access import check_feed_access

            check_feed_access(self.settings, feed_id, "read", symbols=[symbol])
            raise ValueError("指定版本不含该主体")
        fields = {
            "revision",
            "parent_revision",
            "start",
            "end_exclusive",
            "subject_count",
            "row_count",
            "audit_state",
            "eligibility",
            "merge_summary_json",
            "created_at",
            "storage_kind",
        }
        versions = [
            {key: value for key, value in entry.items() if key in fields}
            for entry in self.revisions(history=True, feed_id=feed_id)
        ]
        for version in versions:
            if access_rule(self.settings, feed_id).symbols is not None:
                source_row = feed_version(self.registry, feed_id, version["revision"])
                scoped = manifest_view(self.settings, feed_manifest(source_row))
                version.update(
                    {
                        field: scoped[field]
                        for field in (
                            "subject_count",
                            "row_count",
                            "start",
                            "end_exclusive",
                            "eligibility",
                        )
                    }
                )
            version["merge_summary"] = json.loads(version.pop("merge_summary_json"))
        chosen = symbol or (subjects[0] if subjects else None)
        sample = (
            preview_feed(self.registry, row, chosen)
            if row["audit_state"] == "passed" and chosen is not None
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
            from qrs.data.assets.access import install_run_visibility

            visible = install_run_visibility(connection, self.settings, feed_id=feed_id)
            rows = connection.execute(
                "SELECT run_id,state,error_code,error_summary,next_retry_at,"
                "started_at,finished_at,published_revision FROM data_runs "
                "WHERE (dataset_key IN ("
                + marks
                + ") OR pipeline_id=? OR json_extract(metadata_json,'$.feed_id')=?) "
                "AND (source_id=? OR json_extract(metadata_json,'$.feed_id')=?) "
                f"AND {visible} ORDER BY started_at DESC,run_id DESC LIMIT 20",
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
