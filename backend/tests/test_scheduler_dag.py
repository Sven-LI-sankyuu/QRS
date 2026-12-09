"""回归主档与行情同刻到期的依赖竞态，等待不伪造失败运行。"""

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from qrs.config import Settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.pipelines.scheduler import (
    dependencies_ready,
    validate_dependency_graph,
)


def test_dependency_wait_then_same_target_publish(tmp_path):
    """下游先等待，上游发布同目标后自动获得执行资格，零假失败。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    store = DataOpsStore(settings)
    pipeline = {
        "pipeline_id": "alpaca.us_equity.1d.raw",
        "source_id": "alpaca",
        "dataset_key": "feed:alpaca.us_equity.1d.raw",
        "label": "Alpaca",
    }
    now = datetime(2026, 12, 9, 8, 30, tzinfo=UTC)
    assert not dependencies_ready(store, pipeline, "2026-12-08", now=now)
    assert not dependencies_ready(
        store, pipeline, "2026-12-08", now=now + timedelta(minutes=1)
    )
    with store.connect(readonly=True) as db:
        assert db.execute("SELECT COUNT(*) FROM data_runs").fetchone()[0] == 0
        assert (
            db.execute("SELECT state FROM data_dependency_waits").fetchone()[0]
            == "waiting_dependency"
        )
    feed = get_feed("massive.us_security_master.1d")
    batch = pd.DataFrame(
        {
            "symbol": ["SPY"],
            "timestamp": pd.to_datetime(["2026-12-08T05:00:00Z"]),
            "available_at": pd.to_datetime(["2026-12-08T23:00:00Z"]),
            "active": [True],
        }
    )
    merge_feed(settings, feed.feed_id, batch, feed.contract(), eligibility="research")
    assert dependencies_ready(
        store, pipeline, "2026-12-08", now=now + timedelta(minutes=2)
    )
    with store.connect(readonly=True) as db:
        assert (
            db.execute("SELECT COUNT(*) FROM data_dependency_waits").fetchone()[0] == 0
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM data_runs WHERE state='failed'"
            ).fetchone()[0]
            == 0
        )


def test_dependency_timeout_is_single_real_failure(tmp_path, monkeypatch):
    """超过两小时形成一次带证据的失败与统一通知，重复心跳不刷屏。"""
    from qrs.data.pipelines import pipeline_worker

    settings = Settings(tmp_path, tmp_path / "storage")
    store = DataOpsStore(settings)
    emitted = []
    monkeypatch.setattr(
        pipeline_worker, "emit_transition", lambda *args, **kwargs: emitted.append(args)
    )
    pipeline = {
        "pipeline_id": "alpaca.us_equity.1d.raw",
        "source_id": "alpaca",
        "dataset_key": "feed:alpaca.us_equity.1d.raw",
        "label": "Alpaca",
    }
    now = datetime(2026, 12, 9, 8, 30, tzinfo=UTC)
    for minutes in [0, 119, 120, 121]:
        assert not dependencies_ready(
            store, pipeline, "2026-12-08", now=now + timedelta(minutes=minutes)
        )
    assert len(emitted) == 1
    with store.connect(readonly=True) as db:
        row = db.execute("SELECT * FROM data_runs").fetchone()
        assert (
            row["state"] == "failed"
            and row["error_code"] == "FEED_DEPENDENCY_NOT_READY"
        )


def test_dependencies_are_excluded_from_contract_and_cycles_fail():
    """运行依赖不改写历史行情合同，环和未知上游在启动前拒绝。"""
    feed = get_feed("alpaca.us_equity.1d.raw")
    assert feed.depends_on == ("massive.us_security_master.1d",)
    assert "depends_on" not in feed.contract()
    other = get_feed("massive.us_security_master.1d")
    with pytest.raises(ValueError, match="环"):
        validate_dependency_graph(
            [feed, other.model_copy(update={"depends_on": (feed.feed_id,)})]
        )
