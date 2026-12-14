"""执行声明式标准源增量获取，复用来源审计和四门禁合并，原件保持不可变。"""

from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feeds import get_feed, register_feed_definitions
from qrs.data.assets.index import DataIndex
from qrs.data.sources.provider_contracts import IngestRequest, ingestion_request_hash
from qrs.io import read_json, read_yaml

from .ingestion import _validated_snapshot, audit_snapshot, ingest_dataset
from .pipeline_catalog import feed_pipeline_config


def scheduled_request(settings: Settings, feed_id: str, target: str) -> IngestRequest:
    """冻结增量日期，低频来源原有证券关系和修订政策全部保留。"""
    config = feed_pipeline_config(settings)[feed_id]
    value = deepcopy(
        config.get("request")
        or read_yaml(settings.backend_root / config["request_file"])
    )
    registry = DataIndex(settings)
    rows = registry._rows(
        "SELECT start,end_exclusive FROM feed_revisions WHERE feed_id=? "
        "AND storage_kind='partitioned' "
        "ORDER BY created_at DESC LIMIT 1",
        (feed_id,),
    )
    end = date.fromisoformat(target) + timedelta(days=1)
    overlap = config.get("overlap_days", 7)
    if type(overlap) is not int or overlap < 0:
        raise ValueError("标准源重叠天数必须为非负整数")
    start = (
        date.fromisoformat(rows[0]["end_exclusive"]) - timedelta(days=overlap)
        if rows
        else end - timedelta(days=31)
    )
    if feed_id == "fred.us_macro" and rows:
        start = date.fromisoformat(rows[0]["start"])
    substitutions = {
        "{target}": target,
        "{end}": end.isoformat(),
        "{start}": start.isoformat(),
    }

    def expand(item: Any) -> Any:
        """仅替换整值日期占位符，不解释任意模板表达式。"""
        if isinstance(item, dict):
            return {key: expand(child) for key, child in item.items()}
        if isinstance(item, list):
            return [expand(child) for child in item]
        return substitutions.get(item, item) if isinstance(item, str) else item

    value = expand(value)
    query = value["query"]
    universe = config.get("symbols_from_feed")
    if universe is not None:
        from qrs.data.assets.feed_references import reference_frame

        _, frame = reference_frame(
            registry, universe["feed_id"], start=target, end_exclusive=end.isoformat()
        )
        for column, accepted in universe.get("filters", {}).items():
            frame = frame.loc[frame[column].isin(accepted)]
        symbols = sorted(set(frame["symbol"]) | set(query.get("symbols", [])))
        if not symbols:
            raise ValueError("标准源动态标的范围为空")
        query["symbols"] = symbols
    if query["kind"] == "sec_financial":
        query["end_exclusive"] = end.isoformat()
    if query["kind"] == "sec_industry":
        query["end_exclusive"] = (
            end.replace(day=1)
            if query.get("monthly_from") is not None
            else date(end.year, ((end.month - 1) // 3) * 3 + 1, 1)
        ).isoformat()
    return IngestRequest.model_validate(value)


def refresh_feed(settings: Settings, feed_id: str, target: str) -> dict[str, Any]:
    """获取一批并审计，注册通过后从索引核对真实合并版本。"""
    registry = DataIndex(settings)
    register_feed_definitions(registry)
    config = feed_pipeline_config(settings)[feed_id]
    if get_feed(feed_id).provider == "binance":
        from qrs.data.sources.binance.history import collect_history

        request = config["request"]
        end = date.fromisoformat(target) + timedelta(days=1)
        start = end - timedelta(days=config.get("overlap_days", 7))
        result = collect_history(
            settings,
            feed_id,
            request["symbols"],
            str(start),
            str(end),
            archive=request.get("archive", False),
            spot_mirror=request.get("spot_mirror", False),
        )
        return dict(
            feed_id=feed_id,
            feed_revision=result["revision"],
            reused_bytes=result["reused_bytes"],
        )
    preserve_gaps = config.get("preserve_daily_gaps", False)
    if not isinstance(preserve_gaps, bool):
        raise ValueError("保留日线缺口配置必须为布尔值")
    from qrs.data.assets.feed_merge import merge_feed
    from qrs.data.assets.feed_references import latest_feed, reference_frame

    for dependency in config.get("dependencies", []):
        if not registry._rows(
            "SELECT 1 FROM feed_revisions WHERE feed_id=? LIMIT 1", (dependency,)
        ):
            raise ValueError(
                f"FEED_DEPENDENCY_NOT_READY：依赖缺少已审计版本：{dependency}"
            )
        row = latest_feed(registry, dependency)
        if not row["start"] <= target < row["end_exclusive"]:
            raise ValueError(
                f"FEED_DEPENDENCY_NOT_READY：盘前依赖尚未覆盖目标日：{dependency}"
            )

    rows = registry._rows(
        "SELECT revision,start,end_exclusive FROM feed_revisions WHERE feed_id=? "
        "AND storage_kind='partitioned' ORDER BY created_at DESC LIMIT 1",
        (feed_id,),
    )
    if rows and rows[0]["start"] <= target < rows[0]["end_exclusive"]:
        end = str(date.fromisoformat(target) + timedelta(days=1))
        reference, frame = reference_frame(
            registry, feed_id, start=target, end_exclusive=end
        )
        required = set(config.get("request", {}).get("query", {}).get("symbols", []))
        if missing := sorted(required - set(frame.symbol)):
            raise ValueError(f"标准源目标日缺少显式固定标的：{missing}")
        result = merge_feed(
            settings,
            feed_id,
            frame,
            get_feed(feed_id).contract(),
            registry=registry,
            source_refs=[
                {
                    "source_id": "data_feed",
                    "dataset_id": feed_id,
                    "revision": reference["revision"],
                }
            ],
            preserve_daily_gaps=preserve_gaps,
        )
        return {
            "feed_id": feed_id,
            "feed_revision": result["revision"],
            "reused_bytes": result["reused_bytes"],
        }
    request = scheduled_request(settings, feed_id, target)
    # 仅恢复与本轮完全相同且已登记通过的原件，不回退到旧请求。
    candidates = registry._rows(
        "SELECT revision,path FROM datasets WHERE source_id=? AND dataset_id=? "
        "AND status='passed' ORDER BY created_at DESC LIMIT 1",
        (request.source_id, request.dataset_id),
    )
    resume = None
    if candidates:
        candidate = candidates[0]
        path = Path(candidate["path"])
        if (path / "manifest.json").is_file() and read_json(path / "manifest.json").get(
            "request_hash"
        ) == ingestion_request_hash(request.model_dump(mode="json")):
            resume = candidate["revision"]
    result = ingest_dataset(settings, request, resume=resume)
    if result["status"] != "published":
        raise RuntimeError("标准源获取尚未完整发布")
    path = Path(result["path"])
    from .timing import stage

    with stage("audit"):
        report = (
            _validated_snapshot(path)[1]
            if (path / "quality_report.json").exists()
            else audit_snapshot(path)
        )
    receipt = registry.register_dataset(
        result["manifest"], report["status"], path, preserve_daily_gaps=preserve_gaps
    )
    if report["status"] != "passed":
        raise ValueError(f"标准源来源审计未通过：{report['errors']}")
    if not receipt or receipt["feed_id"] != feed_id:
        raise ValueError("标准源缺少本次合并回执")
    row = feed_version(registry, feed_id, receipt["revision"])
    if row["audit_state"] != "passed":
        raise ValueError("标准源合并版本未通过审计")
    if not row["start"] <= target < row["end_exclusive"]:
        raise ValueError("标准源合并后仍未覆盖请求目标日")
    return {"feed_id": get_feed(feed_id).feed_id, "feed_revision": row["revision"]}
