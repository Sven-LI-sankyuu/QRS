"""核验采集恢复、日线补发和拒收归档对同一账本的影响。"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

from qrs.config import Settings
from qrs.data.instruments.instruments import quote_symbols
from qrs.data.pipelines import feed_maintenance, scheduler
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.query.data_feeds import DataFeedQuery
from qrs.data.query.data_operations import DataOperationsQuery
from qrs.data.query.data_status import _failure_issues
from qrs.data.sources.provider_contracts import ingestion_request_hash
from qrs.storage.locking import exclusive_lock

FEED = "alpaca.us_equity.1d.raw"


def test_quoted_identity():
    """临时代码独立取价，不能混入普通股、跨越身份或在同日重复。"""
    frame = pd.DataFrame(
        dict(
            symbol=["ABC", "ABCw", "ABCw"],
            composite_figi=["A", "B", "C"],
            reference_date=["2025-01-02", "2025-01-02", "2025-01-03"],
        )
    )
    alias = dict(
        symbol="ABCw",
        composite_figi="B",
        quote="ABC.WI",
        start="2025-01-02",
        end_exclusive="2025-01-03",
    )
    assert quote_symbols(frame, [alias]).tolist() == ["ABC", "ABC.WI", "ABCw"]
    assert frame.symbol.tolist() == ["ABC", "ABCw", "ABCw"]
    for bad in (
        [alias, alias],
        [alias | dict(quote="ABC")],
        [alias | dict(end_exclusive="2025-01-04")],
        [alias | dict(start="2025-01-03")],
        [alias | dict(wrong="typo")],
    ):
        with pytest.raises(ValueError, match="映射|共用"):
            quote_symbols(frame, bad)


@pytest.fixture
def store(tmp_path):
    """为每个用例建立独立的本地账本。"""
    return DataOpsStore(Settings(tmp_path, tmp_path / "storage"))


def test_recover_interrupted_runs_uses_process_and_lock(store):
    """旧主机名不影响回收，仍在执行的手工作业和持锁任务继续运行。"""
    for key, metadata in (
        ("old-manual-gone", {"owner_pid": 99999999, "owner_host": "old"}),
        ("old-manual-active", {"owner_host": "old"}),
        ("old-scheduled", {"worker_pid": 99999999, "worker_host": "old"}),
    ):
        scheduled = "worker_pid" in metadata
        store.record_run_start(
            key,
            "feed:" + FEED,
            pipeline_id=FEED if scheduled else None,
            source_id="alpaca",
            trigger="scheduled" if scheduled else "manual",
            target_date="2026-12-01",
            started_at=(datetime.now(UTC) - timedelta(hours=3)).isoformat(),
            metadata=metadata,
        )
    with exclusive_lock(store.settings.storage_root / "data_ops" / f"{FEED}.lock"):
        scheduler.recover_abandoned_runs(store)
        assert store.run("old-scheduled")["state"] == "running"
    scheduler.recover_abandoned_runs(store)
    assert store.run("old-manual-active")["state"] == "running"
    for key in ("old-manual-gone", "old-scheduled"):
        assert store.run(key)["state"] == "failed"
        assert store.run(key)["error_code"] == "INTERNAL_ERROR"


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


@pytest.mark.parametrize("kind", [None, "dataset_revision"])
def test_verified_manual_merge_only_settles_matching_day(
    store, monkeypatch, tmp_path, kind
):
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
    assert check("2026-12-14", {**source, "kind": "other"}) == "failed"
    assert (
        check("2026-12-14", {**source, "kind": "dataset_revision", "unknown": 1})
        == "failed"
    )
    expected.model_dump.return_value = {"query": {"symbols": ["OTHER"]}}
    assert check("2026-12-14") == "failed"
    expected.model_dump.return_value = request
    ref = {**source, "kind": kind} if kind else source
    assert check("2026-12-14", ref) == "superseded"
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
    assert [r["target_date"] for r in store.resolved_failures()] == ["2026-12-14"]
    repaired = store.resolved_failures_since(FEED, "alpaca", "feed:" + FEED, "")
    assert [r["target_date"] for r in repaired] == ["2026-12-14"]
    p = store.pipelines()[0]
    assert store.publication(p, "2026-12-11") is None
    assert store.publication(p, "2026-12-14")["published_revision"] == "rev"
    assert store.publication(p, "2026-12-14")["trigger"] == "manual"
    assert store.publication({**p, "source_id": "other"}, "2026-12-14") is None
    _run(store, "scheduled", day="2026-12-15", error=None)
    assert store.publication(p, "2026-12-15")["trigger"] == "scheduled"
    assert store.publication(p, "2026-12-16") is None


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
