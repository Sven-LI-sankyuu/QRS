"""核验采集恢复、日线补发和拒收归档对同一账本的影响。"""

import json
from unittest.mock import Mock

import pandas as pd
import pytest

from qrs.config import Settings
from qrs.data.pipelines import feed_maintenance
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.query.data_feeds import DataFeedQuery
from qrs.data.query.data_operations import DataOperationsQuery
from qrs.data.query.data_status import _failure_issues
from qrs.data.sources.provider_contracts import ingestion_request_hash

FEED = "alpaca.us_equity.1d.raw"


@pytest.fixture
def store(tmp_path):
    """为每个用例建立独立的本地账本。"""
    return DataOpsStore(Settings(tmp_path, tmp_path / "storage"))


def _run(store, key, *, source="alpaca", day=None, metadata=None, error="PARSE_ERROR"):
    """写入一条手工或定时尝试。"""
    store.record_run_start(
        key,
        "feed:" + FEED,
        pipeline_id=FEED if day else None,
        source_id=source,
        trigger="scheduled" if day else "manual",
        target_date=day,
        metadata=metadata,
    )
    if error:
        store.record_run_failure(
            key, error, "试验", evidence_path=key + ".json", next_retry_at=None
        )
    else:
        store.record_run_success(key, "rev")


def test_exact_request_resume(store):
    """原请求补齐后只关闭对应手工采集，保留来源、范围不符和未知请求。"""
    digest = {"request_hash": "x" * 64}
    _run(store, "same", metadata=digest)
    _run(store, "other", metadata=digest, source="elsewhere")
    _run(store, "distinct", metadata={"request_hash": "z" * 64})
    _run(store, "unknown")
    _run(store, "resume", metadata=digest, error=None)
    old = store.run("same")
    assert old["state"] == "superseded" and old["evidence_path"] == "same.json"
    assert json.loads(old["metadata_json"])["resolved_by"] == "resume"
    assert all(
        store.run(k)["state"] == "failed" for k in ("other", "distinct", "unknown")
    )


def test_rejected_batch_stays_failed_in_history(store):
    """归档与成功替代分开，当前状态、作业和源目录同步，下一次失败仍须告警。"""
    _run(store, "rejected")
    assert _failure_issues(store) == {(FEED, "PARSE_ERROR")}
    store.archive_manual_failure("rejected", "原件超出时段，拒收")
    ops = DataOperationsQuery(store.settings, None)
    assert not _failure_issues(store) and ops.runs()["total"] == 0
    assert not DataFeedQuery(store.settings, None)._attempts()
    assert ops.runs(active_only=False)["items"][0]["state"] == "failed"
    assert json.loads(store.run("rejected")["metadata_json"])["archive_reason"]
    _run(store, "new")
    assert _failure_issues(store) == {(FEED, "PARSE_ERROR")}
    for key, kwargs in (
        ("scheduled", {"day": "2026-12-14"}),
        ("conflict", {"error": "HISTORICAL_REVISION_CONFLICT"}),
        ("unfinished", {"error": "ACQUISITION_INCOMPLETE"}),
        ("done", {"error": None}),
    ):
        _run(store, key, **kwargs)
        with pytest.raises(ValueError):
            store.archive_manual_failure(key, "拒收")


def test_verified_manual_merge_only_settles_matching_day(store, monkeypatch, tmp_path):
    """缺日、标的范围不同、来源快照不符均不能解除定时失败。"""
    _run(store, "prior", day="2026-12-11")
    _run(store, "pending", day="2026-12-14")
    _run(store, "published", error=None)
    request = {"query": {"end_exclusive": "2026-12-15", "symbols": ["ABC"]}}
    source = dict(source_id="alpaca", dataset_id="bars", revision="snapshot")
    manifest = dict(
        **source, request=request, request_hash=ingestion_request_hash(request)
    )
    receipt = dict(feed_id=FEED, revision="rev", run_id="published")
    version = dict(
        audit_state="passed",
        parent_revision="old",
        path=tmp_path,
        revision="rev",
        end_exclusive="2026-12-15",
    )
    expected = Mock()
    expected.model_dump.return_value = request
    monkeypatch.setattr(
        feed_maintenance, "scheduled_request", Mock(return_value=expected)
    )
    monkeypatch.setattr(
        feed_maintenance, "feed_pipeline_config", lambda _: {FEED: {"request": request}}
    )
    monkeypatch.setattr(
        feed_maintenance,
        "feed_version",
        lambda _, feed, rev: (
            version if rev == "rev" else {"end_exclusive": "2026-12-12"}
        ),
    )

    def check(day, ref=source):
        """为实际合并回执提供受控来源和分区日期。"""
        (tmp_path / "manifest.json").write_text(json.dumps({"source_refs": [ref]}))
        frame = pd.DataFrame(dict(timestamp=pd.to_datetime([day + "T15:00:00Z"])))
        feed_maintenance.reconcile_daily_merge(store, receipt, manifest, frame)
        return store.run("pending")["state"]

    assert check("2026-12-11") == "failed"
    assert check("2026-12-14", {**source, "revision": "other"}) == "failed"
    expected.model_dump.return_value = {"query": {"symbols": ["OTHER"]}}
    assert check("2026-12-14") == "failed"
    expected.model_dump.return_value = request
    assert check("2026-12-14") == "superseded"
    assert [item["target_date"] for item in store.unresolved()] == ["2026-12-11"]
    store.configure(
        dict(
            pipeline_id=FEED,
            label="日线",
            dataset_key="feed:" + FEED,
            kind="feed",
            calendar="XNYS",
            source_id="alpaca",
            schedule_rule="daily_pre_open:XNYS",
            enabled=True,
        )
    )
    from qrs.data.assets.index import ReadonlyDataIndex

    registry = ReadonlyDataIndex(store.settings)
    view = DataOperationsQuery(store.settings, registry).pipelines()["pipelines"][0]
    assert view["last_run"]["state"] == "superseded"
    assert view["last_run"]["error_summary"] is None
    assert view["unresolved"][0]["target_date"] == "2026-12-11"
    assert store.run("pending")["error_summary"] == "试验"


def test_audited_restriction_does_not_grant_research(store):
    """已审计且限制使用的版本可查，不进入待审核或研究可用计数。"""
    from qrs.data.assets.feed_merge import merge_feed
    from qrs.data.assets.feeds import get_feed
    from qrs.data.query.data_status import data_status, research_coverage

    store.settings.ensure_directories()
    definition = get_feed("massive.us_security_master.1d")
    batch = pd.DataFrame(
        dict(
            symbol=["ABC"],
            timestamp=pd.to_datetime(["2026-12-08T05:00:00Z"]),
            available_at=pd.to_datetime(["2026-12-08T23:00:00Z"]),
            active=[True],
        )
    )
    merge_feed(
        store.settings,
        definition.feed_id,
        batch,
        definition.contract(),
        eligibility="none",
    )
    status = data_status(store.settings, "ABC")
    assert status.issues == []
    assert status.available[0].status == status.symbol_matches[0].status == "restricted"
    assert research_coverage(store.settings) == (0, None)


@pytest.mark.parametrize("first_fixed", ["2026-12-17", "2026-12-18"])
def test_overlapping_failures_keep_identity_until_resolved(store, first_fixed):
    """用真实结案行恢复同一事件。扩大范围、结清后复发更新身份，缩小不变。"""
    from qrs.api.queries.alerts import identify
    from qrs.api.queries.overview_query import _data_alerts

    days = ["2026-12-17", "2026-12-18"]
    job = dict(
        kind="maintenance",
        enabled=True,
        pipeline_id=FEED,
        job_id="sample",
        label="看盘",
        dataset_id=FEED,
        next_run_at=None,
    )
    session = dict(
        source_id="alpaca",
        dataset_id=FEED,
        target_session=days[-1],
        last_published_session="2026-12-16",
        previous_dates={days[1]: days[0]},
    )

    def alerts():
        """同时核对展示范围和已读身份。"""
        rows = store.unresolved()
        missing = [r["target_date"] for r in rows]
        session.update(
            covered_dates=[d for d in days if d not in missing],
            lagging=bool(missing),
            missing_dates=missing,
        )
        job["failures"] = rows
        result = _data_alerts([job], {FEED: session}, store)
        for alert in result:
            identify(alert)
            assert [d for d in days if d in alert["title"]] == missing
        return [(a["issue_id"], a["occurrence"]) for a in result]

    _run(store, "one", day=days[0])
    first = alerts()
    _run(store, "two", day=days[1])
    expanded = alerts()
    assert len(expanded) == 1 and expanded != first
    _run(store, "partial", day=first_fixed, error=None)
    assert alerts() == expanded
    _run(store, "complete", day=next(d for d in days if d != first_fixed), error=None)
    assert not alerts()
    _run(store, "again", day=days[0])
    assert alerts() not in [first, expanded]
