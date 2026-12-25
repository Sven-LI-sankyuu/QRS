"""核验离线体检速度、索引异常呈现和密钥脱敏。"""

import json

from qrs.config import Settings
from qrs.data.pipelines.doctor import data_doctor


def test_empty_workspace_is_readonly_and_secret_status_is_redacted(
    tmp_path, monkeypatch
):
    """未初始化存储可体检且不写数据库，凭据只暴露配置状态。"""
    settings = Settings(tmp_path, tmp_path / "absent")
    monkeypatch.setenv("MASSIVE_API_KEY", "very-secret-never-output")
    report = data_doctor(settings)
    assert report["credentials"]["MASSIVE_API_KEY"] == "configured"
    assert "very-secret" not in json.dumps(report)
    assert not settings.storage_root.exists() and report["elapsed_s"] < 2


def test_published_feeds_and_missing_manifest_are_reported(demo_settings, tmp_path):
    """正式样本四源可读，索引指向不存在文件会明确报告故障。"""
    from unittest.mock import patch

    settings, _ = demo_settings
    report = data_doctor(settings)
    assert len(report["feeds"]) == 4 and all(
        item["status"] == "published" for item in report["feeds"]
    )
    assert report["elapsed_s"] < 2 and report["dependency_graph"]["status"] == "passed"
    original = __import__("pathlib").Path.is_file

    def missing(path):
        """仅模拟清单丢失，其他文件事实保持真实。"""
        return False if path.name == "manifest.json" else original(path)

    with patch("pathlib.Path.is_file", missing):
        bad = data_doctor(settings)
    assert any(issue["code"] == "INDEX_STORAGE_MISMATCH" for issue in bad["issues"])


def test_indexed_coverage_detects_internal_gap(tmp_path, monkeypatch):
    """最末日已发布仍保留中间缺口，缺同版凭证时不能把水位当成逐日核验。"""
    from datetime import UTC, datetime

    from qrs.data.query.market_watch import indexed_sessions
    from qrs.storage import sqlite_index

    workspace = Settings(tmp_path, tmp_path / "storage", tmp_path)
    pipeline = dict(pipeline_id="cn", source_id="sample", dataset_key="watch:sample")
    dates = ["2026-12-16", "2026-12-18"]
    now = datetime(2026, 12, 20, tzinfo=UTC)

    def evidence(path, sql, args):
        """核对离线读取所限定的身份。"""
        assert args[:3] == ("cn", "sample", "watch:sample")
        return [{"dates": json.dumps(dates)}] if args[3] == "current" else []

    monkeypatch.setattr(sqlite_index, "readonly_rows", evidence)
    args = workspace, pipeline, dict(revision="current"), {}, now
    result = indexed_sessions(*args)
    assert result["missing_dates"] == ["2026-12-17"] and result["lagging"]
    dates.append("2026-12-17")
    assert not indexed_sessions(*args)["lagging"]
    other = indexed_sessions(workspace, pipeline, dict(revision="other"), {}, now)
    assert other["coverage"] == "unverified" and not other["covered_dates"]


def test_published_day_does_not_hide_a_later_failed_update(tmp_path):
    """同日已有可用行情，后续解析失败要等同源核验才能结案。"""
    import sqlite3
    from datetime import UTC, datetime

    from qrs.api.queries.overview_query import _data_alerts
    from qrs.data.assets.feeds import pipeline_feed_id
    from qrs.data.assets.index import ReadonlyDataIndex
    from qrs.data.pipelines.ops_store import DataOpsStore
    from qrs.data.query.data_operations import DataOperationsQuery
    from qrs.io import sha256_file

    cfg = Settings(tmp_path, tmp_path / "storage", tmp_path / "workspace")
    cn = dict(
        pipeline_id="cn",
        label="看盘",
        dataset_key="benchmark_library:cn-market-watch-1d",
        kind="market_watch",
        calendar="XSHG",
        source_id="eastmoney",
        schedule_rule="daily_post_close:XSHG:30",
        enabled=True,
    )
    store = DataOpsStore(cfg)
    store.configure(cn)
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    day = "2026-12-18"
    sessions = {
        "cn": dict(
            source_id=cn["source_id"],
            dataset_id=cn["dataset_key"].split(":")[1],
            covered_dates=[day],
            target_session=day,
            last_published_session=day,
            lagging=False,
        )
    }
    query = DataOperationsQuery(cfg, ReadonlyDataIndex(cfg))

    def attempt(key, hour, source="eastmoney"):
        """为每次更新保留独立的时序和来源。"""
        store.record_run_start(
            key,
            cn["dataset_key"],
            pipeline_id="cn",
            source_id=source,
            trigger="scheduled",
            target_date=day,
            started_at=f"{day}T{hour:02}:00:00Z",
            metadata={"pipeline": cn},
        )
        finished = f"{day}T{hour:02}:01:00Z"
        if key == "bad":
            store.record_run_failure(
                key,
                "PARSE_ERROR",
                "坏样本",
                evidence_path=None,
                next_retry_at=None,
                finished_at=finished,
            )
        else:
            store.record_run_success(
                key, "v1", covered_dates={day}, finished_at=finished
            )

    import os

    store.heartbeat(os.getpid(), now.isoformat())
    with store.connect() as db:
        db.execute("UPDATE scheduler_heartbeats SET heartbeat_at=?", (now.isoformat(),))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            dict(revision="v1", symbols=["test"], upstream_source_id=cn["source_id"])
        )
    )
    cfg.registry_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(cfg.registry_path) as db:
        db.execute(
            "CREATE TABLE feed_revisions(feed_id,revision,end_exclusive,"
            "audit_state,eligibility,path,manifest_sha256,storage_kind,created_at)"
        )
        db.execute(
            "INSERT INTO feed_revisions VALUES(?,?,?,?,?,?,?,?,?)",
            (
                pipeline_feed_id("cn", cn["source_id"]),
                "v1",
                "2026-12-19",
                "passed",
                "display_only",
                str(tmp_path),
                sha256_file(manifest),
                "partitioned",
                "2026-12-18T08:01:00Z",
            ),
        )
    attempt("good", 8)
    attempt("bad", 9)
    for source in [None, "other"]:
        if source:
            attempt("unrelated", 10, source)
        assert store.run("bad")["state"] == "failed"
        report = data_doctor(cfg, now=now)
        assert [i["code"] for i in report["issues"]] == ["PARSE_ERROR"]
        assert report["feeds"][0]["missing_dates"] == []
        jobs = query.jobs(sessions=sessions, now=now)
        assert jobs[0]["phase"] == "failed"
        (alert,) = _data_alerts(jobs, sessions)
        assert "维护失败" in alert["title"] and "缺" not in alert["title"]
    attempt("verified", 11)
    assert store.run("bad")["state"] == "superseded"
    assert data_doctor(cfg, now=now)["status"] == "ok"
    assert not _data_alerts(query.jobs(sessions=sessions, now=now), sessions)


def test_heartbeat_is_judged_after_read_unless_replaying(tmp_path, monkeypatch):
    """体检期间续跳应健康，显式回放、未来、过期、缺失与身份冲突仍拒绝。"""
    import os
    from datetime import UTC, datetime, timedelta

    from qrs.data.pipelines import doctor
    from qrs.data.pipelines.ops_store import DataOpsStore
    from qrs.data.query import data_operations

    cfg = Settings(tmp_path, tmp_path / "storage", tmp_path / "workspace")
    store = DataOpsStore(cfg)
    store.configure(
        dict(
            pipeline_id="cn",
            label="看盘",
            dataset_key="benchmark_library:cn-market-watch-1d",
            kind="market_watch",
            calendar="XSHG",
            source_id="eastmoney",
            schedule_rule="daily_post_close:XSHG:30",
            enabled=True,
        )
    )
    start = datetime(2026, 12, 18, 11, 12, 21, tzinfo=UTC)
    end = start + timedelta(seconds=7)

    class Clock(datetime):
        """分别固定体检开始与查询读完心跳的时刻。"""

        current = start

        @classmethod
        def now(cls, tz=None):
            """返回测试为此阶段设置的绝对时刻。"""
            return cls.current.astimezone(tz)

    monkeypatch.setattr(doctor, "datetime", Clock)
    monkeypatch.setattr(data_operations, "datetime", Clock)
    original = data_operations.DataOperationsQuery.pipelines
    beat = None
    mismatch = False

    def during(self, **kwargs):
        """在开始检查后、读取运维表前续跳。"""
        if beat is not None:
            store.heartbeat(os.getpid(), start.isoformat())
            with store.connect() as db:
                db.execute(
                    "UPDATE scheduler_heartbeats SET heartbeat_at=?",
                    (beat.isoformat(),),
                )
                if mismatch:
                    db.execute(
                        "UPDATE scheduler_heartbeats SET process_instance='other'"
                    )
        Clock.current = end
        return original(self, **kwargs)

    monkeypatch.setattr(data_operations.DataOperationsQuery, "pipelines", during)

    def check(expected, now=None):
        """同时检查状态与专属告警，其他未发布来源不影响结论。"""
        Clock.current = start
        result = data_doctor(cfg, now=now)
        assert result["scheduler"]["healthy"] is expected
        assert (
            any(i["code"] == "SCHEDULER_HEARTBEAT_STALE" for i in result["issues"])
            is not expected
        )

    check(False)
    beat = start + timedelta(seconds=2)
    check(True)
    check(False, now=start)
    check(True, now=end)
    beat = end - timedelta(seconds=90)
    check(False)
    beat = end - timedelta(seconds=89)
    check(True)
    beat = end + timedelta(seconds=1)
    check(False)
    beat = end
    mismatch = True
    check(False)
