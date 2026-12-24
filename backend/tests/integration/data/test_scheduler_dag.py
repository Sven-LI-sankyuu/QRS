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


def test_actual_target_day_and_frozen_parent(tmp_path):
    """同月有前后分区仍不能放行中间缺日、左界外或右界外的交易。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    settings.ensure_directories()
    store = DataOpsStore(settings)
    feed = get_feed("massive.us_security_master.1d")
    batch = pd.DataFrame(
        dict(
            symbol=["AAA", "BBB"],
            timestamp=pd.to_datetime(["2026-12-07T05:00Z", "2026-12-09T05:00Z"]),
            available_at=pd.to_datetime(["2026-12-07T23:00Z", "2026-12-09T23:00Z"]),
            active=[True, True],
        )
    )
    merge_feed(settings, feed.feed_id, batch, feed.contract(), eligibility="research")
    pipeline = dict(pipeline_id="alpaca.us_equity.1d.raw", source_id="alpaca")
    for day in (6, 8, 10):
        assert not dependencies_ready(store, pipeline, f"2026-12-{day:02}")
    assert dependencies_ready(store, pipeline, "2026-12-09")


def test_workspace_schedule_cycle_and_independent_root(tmp_path, monkeypatch):
    """实际工作区定义与调度依赖共同成环，只阻断受影响的任务。"""
    import yaml

    from qrs.data.pipelines.scheduler import pipeline_target

    settings = Settings(tmp_path, tmp_path / "storage")
    root = settings.config_root / "data"
    (root / "feeds").mkdir(parents=True)
    parent = get_feed("massive.us_security_master.1d")
    a, b = "sample.source", "sample.consumer"
    for key, deps in [(a, [b]), (b, [])]:
        feed = parent.model_copy(
            update=dict(
                feed_id=key, depends_on=tuple(deps), schedule_timezone="Asia/Shanghai"
            )
        )
        (root / "feeds" / (key + ".json")).write_text(feed.model_dump_json())
    path = root / "feed-schedules.yaml"
    rule = "weekly:2:6:30"
    path.write_text(
        yaml.safe_dump(dict(feeds={b: dict(dependencies=[a], schedule=rule)}))
    )
    monkeypatch.setenv("QRS_FEED_SCHEDULES_CONFIG", str(path))
    with pytest.raises(ValueError, match="环"):
        validate_dependency_graph(settings=settings)
    with pytest.raises(ValueError, match="环"):
        dependencies_ready(
            DataOpsStore(settings),
            dict(pipeline_id=b, source_id="sample"),
            "2026-12-22",
        )
    assert (
        validate_dependency_graph(settings=settings, root=parent.feed_id)[
            parent.feed_id
        ]
        == ()
    )
    at = datetime(2026, 12, 22, 22, 30, tzinfo=UTC)
    assert pipeline_target(settings, b, now=at) == "2026-12-22"
    assert pipeline_target(settings, b, now=at - timedelta(seconds=1)) == "2026-12-15"


def test_parent_switch_during_preparation(tmp_path, monkeypatch):
    """真实写入新父版本，子进程即使成功也不允许以另一份父数据验收。"""
    import json
    import subprocess

    from qrs.data.assets.feed_references import target_feed
    from qrs.data.assets.index import DataIndex
    from qrs.data.pipelines.feed_preparation import prepare_feed
    from qrs.data.pipelines.scheduler import parent_versions

    settings = Settings(tmp_path, tmp_path / "storage")
    settings.ensure_directories()
    parent = get_feed("massive.us_security_master.1d")
    child = dict(pipeline_id="alpaca.us_equity.1d.raw", source_id="alpaca")
    target = "2026-12-09"

    def publish(symbol):
        """同一目标日增加不同主体形成精确修订。"""
        frame = pd.DataFrame(
            dict(
                symbol=[symbol],
                timestamp=pd.to_datetime(["2026-12-09T05:00Z"]),
                available_at=pd.to_datetime(["2026-12-09T23:00Z"]),
                active=[True],
            )
        )
        merge_feed(
            settings, parent.feed_id, frame, parent.contract(), eligibility="research"
        )

    publish("AAA")
    with pytest.raises(ValueError, match="缺少标的"):
        target_feed(DataIndex(settings), parent.feed_id, target, symbols=["AAA", "BBB"])
    pinned = parent_versions(settings, child, target)

    def change_parent(*args, **kwargs):
        """模拟命令运行期间另一个合规发布推进父版本。"""
        assert json.loads(kwargs["env"]["QRS_PARENT_VERSIONS"]) == pinned
        publish("BBB")
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", change_parent)
    with pytest.raises(ValueError, match="换版"):
        prepare_feed(
            settings, child, target, dict(prepare_command=["{python}", "{target}"])
        )
    assert parent_versions(settings, child, target) != pinned
