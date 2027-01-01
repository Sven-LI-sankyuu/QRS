"""用独立预期重建按需数据计划中的资格、修订和分离窗口反例。"""

from datetime import date

import pandas as pd
import pytest

from qrs.config import Settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines.daily_collection import collect_daily
from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest

FEED = "demo.us_equity.1d.raw"


def settings_at(path):
    """建立不引用真实配置的隔离工作区。"""
    settings = Settings(path, path / "storage", path)
    settings.ensure_directories()
    return settings


def rows(symbol="A", days=("2026-12-01",), value=1.0, hour=17):
    """生成当日收盘后有发布时间证据的确定行情。"""
    stamps = pd.to_datetime(list(days)).tz_localize("America/New_York")
    return pd.DataFrame(
        dict(
            symbol=symbol,
            timestamp=stamps + pd.Timedelta(hours=16),
            available_at=stamps + pd.Timedelta(hours=hour),
            open=value,
            high=value,
            low=value,
            close=value,
            volume=100.0,
        )
    )


def publish(settings, frame, eligibility="research", **kwargs):
    """通过正式入口发布样本。"""
    return merge_feed(
        settings,
        FEED,
        frame,
        get_feed(FEED, settings).contract(),
        eligibility=eligibility,
        **kwargs,
    )


def prices(settings, revision, symbols, hour=20):
    """从同一冻结版本按明确的决策时刻读值。"""
    return PITDataPanel(
        settings,
        PITPanelRequest(
            price_feed=f"{FEED}@{revision}",
            symbols=symbols,
            start="2026-12-01",
            end_exclusive="2026-12-02",
            decision_at=pd.Timestamp(f"2026-12-01 {hour}:00", tz="America/New_York"),
        ),
    ).prices


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
def test_mixed_qualification(tmp_path, order):
    """探索范围不能被追加批次提升，研究子集仍可精确使用。"""
    settings = settings_at(tmp_path)
    for symbol in order:
        result = publish(
            settings, rows(symbol), "exploration" if symbol == "A" else "research"
        )
    revision = result["revision"]
    for selection in (["A"], ["A", "B"]):
        with pytest.raises(ValueError, match="research|资格"):
            prices(settings, revision, selection)
    assert prices(settings, revision, ["B"]).close.tolist() == [1.0]
    again = publish(settings, rows("A"), "research")
    assert again["revision"] == revision
    with pytest.raises(ValueError, match="research|资格"):
        prices(settings, revision, ["A"])


def test_historical_views(tmp_path):
    """更正版本保留旧发布，普通重采不移动首次可知时刻。"""
    settings = settings_at(tmp_path)
    old = publish(settings, rows())
    new = publish(settings, rows(value=2.0, hour=19), accept_historical_revision=True)
    assert prices(settings, new["revision"], ["A"], 16).empty
    assert prices(settings, new["revision"], ["A"], 18).close.tolist() == [1.0]
    assert prices(settings, new["revision"], ["A"], 20).close.tolist() == [2.0]
    assert prices(settings, old["revision"], ["A"], 20).close.tolist() == [1.0]
    repeat = publish(settings, rows(value=2.0, hour=20))
    assert repeat["revision"] == new["revision"]


@pytest.mark.parametrize("field", ["volume", "reported_amount"])
def test_large_numeric_fact_does_not_hide_small_revision(tmp_path, field):
    """一万亿元中的一元或大成交量中的一股变化仍须留下修订证据。"""
    from qrs.data.assets.feed_merge import HistoricalRevisionConflict

    settings = settings_at(tmp_path)
    before = rows().assign(**{field: 1_000_000_000_000.0})
    original = publish(settings, before)
    changed = before.assign(**{field: 1_000_000_000_001.0})
    with pytest.raises(HistoricalRevisionConflict):
        publish(settings, changed)
    revised = publish(
        settings,
        changed.assign(available_at=changed.available_at + pd.Timedelta(hours=1)),
        accept_historical_revision=True,
    )
    assert revised["changed_rows"] == 1 and revised["revision"] != original["revision"]


def test_disjoint_windows(tmp_path):
    """只补承诺窗口，后续跨窗请求补两天，完整后零出网。"""
    settings = settings_at(tmp_path)
    calls = []

    def fetch(symbol, first, end):
        """计数并返回请求内交易日。"""
        calls.append((first, end))
        days = pd.date_range(first, end, inclusive="left", freq="B").strftime(
            "%Y-%m-%d"
        )
        return rows(symbol, days), {"source": "synthetic"}

    def collect(first, end):
        """以现行日线协调器准备缺口。"""
        return collect_daily(
            settings,
            FEED,
            ["A"],
            date.fromisoformat(first),
            date.fromisoformat(end),
            fetch,
        )

    collect("2026-12-01", "2026-12-02")
    result = collect("2026-12-04", "2026-12-05")
    with pytest.raises(ValueError, match="完整覆盖"):
        read_feed_frame(
            DataIndex(settings),
            FEED,
            result["revision"],
            symbols=["A"],
            start="2026-12-01",
            end_exclusive="2026-12-05",
        )
    collect("2026-12-01", "2026-12-05")
    assert calls[-1] == (date(2026, 12, 2), date(2026, 12, 4))
    assert collect("2026-12-01", "2026-12-05")["requests"] == []
    assert len(calls) == 3


def test_time_correction_is_audited(tmp_path):
    """同值时间纠错生成新审计，撤销错误的旧可知时刻。"""
    settings = settings_at(tmp_path)
    old = publish(settings, rows())
    corrected = publish(
        settings,
        rows(hour=19),
        accept_historical_revision=True,
        availability_correction="合成发布记录证明实际发布时间为19时",
        availability_correction_revision=old["revision"],
    )
    assert corrected["revision"] != old["revision"]
    assert corrected["changed_rows"] == 1
    assert prices(settings, corrected["revision"], ["A"], 18).empty
    assert prices(settings, corrected["revision"], ["A"], 20).close.tolist() == [1.0]
    assert prices(settings, old["revision"], ["A"], 18).close.tolist() == [1.0]


def test_scoped_preparation_ignores_unrelated_backfill(tmp_path, monkeypatch):
    """真实调度入口保留父版，范围内更正和比较集合变化均拒绝。"""
    import json
    import subprocess

    from qrs.data.pipelines.feed_preparation import prepare_feed
    from qrs.data.pipelines.scheduler import parent_versions

    settings = settings_at(tmp_path)
    result = publish(settings, rows())
    child = {"pipeline_id": FEED, "source_id": "demo"}
    config = dict(
        dependencies=[FEED],
        prepare_command=["{python}", "{target}"],
        dependency_scopes={
            FEED: dict(symbols=["A"], start="2026-12-01", end_exclusive="2026-12-02")
        },
    )

    def unrelated(*args, **kwargs):
        """盘前准备中新增不属于依赖范围的旧数据。"""
        assert (
            json.loads(kwargs["env"]["QRS_PARENT_VERSIONS"])[FEED] == result["revision"]
        )
        publish(settings, rows("B", ("2026-11-30",)))
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", unrelated)
    prepared = prepare_feed(settings, child, "2026-12-01", config)
    assert prepared["parent_versions"][FEED] == result["revision"]
    assert (
        parent_versions(settings, child, "2026-12-01", [FEED])[FEED]
        != result["revision"]
    )

    def correction(*args, **kwargs):
        """更正完整依赖窗口内的事实。"""
        publish(settings, rows(value=2, hour=19), accept_historical_revision=True)
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", correction)
    with pytest.raises(ValueError, match="换版"):
        prepare_feed(settings, child, "2026-12-01", config)


def test_workspace_isolation_and_cached_revocation(tmp_path):
    """同池交错追加不继承受限事实，缓存预热后撤权立即生效。"""
    import yaml

    from qrs.data.query.data_feeds import DataFeedQuery

    shared = tmp_path / "shared"
    a = Settings(tmp_path / "a", shared, tmp_path / "a")
    b = Settings(tmp_path / "b", shared, tmp_path / "b")
    a.ensure_directories()
    ar = publish(a, rows("A"))
    br = publish(b, rows("B"))
    assert prices(b, br["revision"], ["B"]).close.tolist() == [1.0]

    from qrs.data.pipelines.ingestion import retain_raw_response

    raw = retain_raw_response(a, FEED, b"synthetic", {"provider": "demo"})
    with pytest.raises(PermissionError, match="其他授权范围"):
        publish(b, rows("C"), source_refs=[raw])
    with pytest.raises(PermissionError):
        prices(b, ar["revision"], ["A"])
    panel = PITDataPanel(
        a,
        PITPanelRequest(
            price_feed=f"{FEED}@{ar['revision']}",
            symbols=["A"],
            start="2026-12-01",
            end_exclusive="2026-12-02",
            decision_at=pd.Timestamp("2026-12-01 20:00", tz="America/New_York"),
        ),
    )
    assert len(panel.prices) == 1
    path = a.config_root / "data/access.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(dict(feeds={FEED: dict(read=False, derive=False)})))
    with pytest.raises(PermissionError):
        _ = panel.prices
    assert DataFeedQuery(a, DataIndex(a)).revisions() == []
    assert prices(b, br["revision"], ["B"]).close.tolist() == [1.0]


def test_retire_during_fetch_prevents_publish(tmp_path):
    """请求已发出后退场，响应可保留但禁止发布；旧版仍可读。"""
    from datetime import UTC, datetime

    from qrs.data.pipelines.ops_store import DataOpsStore

    settings = settings_at(tmp_path)
    old = publish(settings, rows())
    calls = []

    def fetch(symbol, first, end):
        """返回前登记退场决定。"""
        calls.append(symbol)
        DataOpsStore(settings).record_source_decision(
            FEED,
            "retired",
            reason="测试永久断供",
            evidence="synthetic",
            decided_by="test",
            effective_at=datetime.now(UTC).isoformat(),
        )
        return rows(symbol, (str(first),)), {"source": "synthetic"}

    with pytest.raises(PermissionError, match="retired"):
        collect_daily(
            settings, FEED, ["A"], date(2026, 12, 2), date(2026, 12, 3), fetch
        )
    assert calls == ["A"]
    assert prices(settings, old["revision"], ["A"]).close.tolist() == [1.0]
    with pytest.raises(PermissionError):
        collect_daily(
            settings, FEED, ["A"], date(2026, 12, 2), date(2026, 12, 3), fetch
        )
    assert calls == ["A"]


def test_cross_partition_windows_and_incomplete_block(tmp_path):
    """跨年不相邻窗口独立发布；补跨窗时不完整上游响应不能发布成功。"""
    settings = settings_at(tmp_path)
    calls = []
    incomplete = False

    def fetch(symbol, first, end):
        """返回纽约真实交易日，可故意漏掉一个承诺交易日。"""
        from qrs.data.instruments.calendar import calendar_for_range

        cal = calendar_for_range("XNYS", first, end)
        days = (
            cal.sessions_in_range(first, pd.Timestamp(end) - pd.Timedelta(days=1))
            .strftime("%Y-%m-%d")
            .tolist()
        )
        calls.append((first, end))
        if incomplete:
            days = days[:-1]
        return rows(symbol, days), {"source": "synthetic"}

    def collect(first, end):
        """准备固定窗口。"""
        return collect_daily(
            settings,
            FEED,
            ["A"],
            date.fromisoformat(first),
            date.fromisoformat(end),
            fetch,
        )

    collect("2025-12-30", "2025-12-31")
    old = collect("2026-01-05", "2026-01-06")
    incomplete = True
    with pytest.raises(ValueError, match="完整"):
        collect("2025-12-30", "2026-01-06")
    from qrs.data.assets.feed_index import feed_version

    assert feed_version(DataIndex(settings), FEED)["revision"] == old["revision"]
    incomplete = False
    collect("2025-12-30", "2026-01-06")
    assert collect("2025-12-30", "2026-01-06")["requests"] == []


def test_retired_collector_is_not_needed_to_rebuild(tmp_path):
    """删除可重建索引后恢复精确版本，无需采集实现或网络。"""
    from datetime import UTC, datetime

    from qrs.data.assets.feed_index import index_feed_revisions
    from qrs.data.pipelines.ops_store import DataOpsStore

    settings = settings_at(tmp_path)
    result = publish(settings, rows())
    DataOpsStore(settings).record_source_decision(
        FEED,
        "retired",
        reason="合成退场",
        evidence="fixture",
        decided_by="test",
        effective_at=datetime.now(UTC).isoformat(),
    )
    settings.registry_path.unlink()
    assert index_feed_revisions(DataIndex(settings))["indexed_versions"] == 1
    assert prices(settings, result["revision"], ["A"]).close.tolist() == [1.0]

    def forbidden(*args):
        """获准旧版读取和重复准备不能调用采集器。"""
        raise AssertionError("unexpected network")

    assert (
        collect_daily(
            settings, FEED, ["A"], date(2026, 12, 1), date(2026, 12, 2), forbidden
        )["requests"]
        == []
    )


def test_csi_calendar_known_year_boundary():
    """年底窗口在已知日历范围可读，未知年份继续拒绝。"""
    from qrs.data.instruments.calendar import calendar_for_range

    assert (
        len(
            calendar_for_range("XSHG", "2026-12-23", "2026-12-31").sessions_in_range(
                "2026-12-23", "2026-12-31"
            )
        )
        == 7
    )
    window = calendar_for_range("XSHG", "2026-12-31", "2027-01-04")
    sessions = window.sessions_in_range("2026-12-31", "2027-01-04")
    assert sessions.strftime("%Y-%m-%d").tolist() == ["2026-12-31", "2027-01-04"]
    unknown = window.bound_max() + pd.Timedelta(days=1)
    with pytest.raises(ValueError, match="未覆盖"):
        calendar_for_range("XSHG", unknown, unknown)


def test_collector_accepts_qualified_subset_of_mixed_feed(tmp_path):
    """日线协调器允许研究子集，探索部分仍阻断，重复请求零下载。"""
    settings = settings_at(tmp_path)

    def fetch(symbol, first, end):
        """返回一日合成行情。"""
        return rows(symbol), {"source": "fixture"}

    collect_daily(settings, FEED, ["A"], date(2026, 12, 1), date(2026, 12, 2), fetch)
    result = collect_daily(
        settings,
        FEED,
        ["B"],
        date(2026, 12, 1),
        date(2026, 12, 2),
        fetch,
        eligibility="research",
    )
    assert prices(settings, result["revision"], ["B"]).close.tolist() == [1.0]
    assert (
        collect_daily(
            settings,
            FEED,
            ["B"],
            date(2026, 12, 1),
            date(2026, 12, 2),
            fetch,
            eligibility="research",
        )["requests"]
        == []
    )
    with pytest.raises(ValueError, match="资格不足"):
        collect_daily(
            settings,
            FEED,
            ["A"],
            date(2026, 12, 1),
            date(2026, 12, 2),
            fetch,
            eligibility="research",
        )


def test_worker_preserves_scoped_parent_when_backfilled(tmp_path, monkeypatch):
    """通过正式运行账本与工作进程验收无关回填，防止外围重复拦截。"""
    import subprocess

    from qrs.data.pipelines import pipeline_catalog, pipeline_worker
    from qrs.data.pipelines.ops_store import DataOpsStore
    from qrs.data.pipelines.scheduler import parent_versions

    settings = settings_at(tmp_path)
    parent = get_feed("massive.us_security_master.1d")
    child = get_feed("alpaca.us_equity.1d.raw")
    target = "2026-12-01"

    def master(symbol, day):
        """发布历史证券主档。"""
        stamp = pd.Timestamp(day, tz="America/New_York")
        return merge_feed(
            settings,
            parent.feed_id,
            pd.DataFrame(
                dict(
                    symbol=[symbol],
                    timestamp=[stamp],
                    available_at=[stamp],
                    active=[True],
                )
            ),
            parent.contract(),
            eligibility="research",
        )

    first = master("A", target)
    config = dict(
        prepare_command=["{python}", "{target}"],
        dependency_scopes={
            parent.feed_id: dict(
                symbols=["A"], start=target, end_exclusive="2026-12-02"
            )
        },
    )
    monkeypatch.setattr(
        pipeline_catalog,
        "feed_pipeline_config",
        lambda settings: {child.feed_id: config},
    )
    pipeline = dict(
        pipeline_id=child.feed_id,
        source_id="alpaca",
        kind="feed",
        label="fixture",
        dataset_key="feed:" + child.feed_id,
        calendar="XNYS",
        schedule_rule="manual",
        enabled=False,
    )
    store = DataOpsStore(settings)
    store.configure(pipeline)
    pinned = parent_versions(settings, pipeline, target)
    store.record_run_start(
        "worker-fixture",
        pipeline["dataset_key"],
        pipeline_id=child.feed_id,
        source_id="alpaca",
        trigger="manual",
        target_date=target,
        metadata=dict(pipeline=pipeline, parent_versions=pinned),
    )

    def prepare(*args, **kwargs):
        """模拟已授权的准备命令，在其间发布无关回填和真实子输入。"""
        master("B", "2026-11-30")
        merge_feed(
            settings, child.feed_id, rows(), child.contract(), eligibility="research"
        )
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", prepare)
    assert pipeline_worker.execute_pipeline(settings, "worker-fixture") == 0
    assert store.run("worker-fixture")["state"] == "succeeded"
    assert pinned[parent.feed_id] == first["revision"]


def test_known_invalid_time_is_rejected_for_new_research(tmp_path):
    """旧冻结可重放，新冻结不能主动选择已被推翻的可知时间。"""
    from qrs.data.assets.feed_read import validate_new_research_availability

    settings = settings_at(tmp_path)
    old = publish(settings, rows())
    new = publish(
        settings,
        rows(hour=19),
        accept_historical_revision=True,
        availability_correction="合成公告证明19时才公开",
        availability_correction_revision=old["revision"],
    )
    assert prices(settings, old["revision"], ["A"], 18).close.tolist() == [1.0]
    with pytest.raises(ValueError, match="KNOWN_INVALID_AVAILABILITY"):
        validate_new_research_availability(
            settings, f"{FEED}@{old['revision']}", ["A"], "2026-12-01", "2026-12-02"
        )
    validate_new_research_availability(
        settings, f"{FEED}@{new['revision']}", ["A"], "2026-12-01", "2026-12-02"
    )


@pytest.mark.parametrize("derive", [True, False], ids=["research", "read-only"])
def test_unscoped_legacy_needs_explicit_grant_in_shared_storage(tmp_path, derive):
    """按原范围接续旧版，保留只读限制、工作区隔离和原始清单。"""
    from pathlib import Path

    from qrs.data.assets.access import grant_legacy_reference
    from qrs.data.assets.feed_index import feed_version, index_feed_revisions
    from qrs.data.query.data_status import data_status
    from qrs.io import read_json, sha256_file, write_json, write_yaml

    source = settings_at(tmp_path / "original")
    result = publish(source, rows())
    row = feed_version(DataIndex(source), FEED, result["revision"])
    path = Path(row["path"])
    # 独立构造升级前没有授权字段的合成资产，再开始读取与许可验收。
    manifest = read_json(path / "manifest.json")
    manifest.pop("authorization_scope")
    manifest.pop("fact_batches", None)
    manifest.pop("publication_id", None)
    for partition in manifest["partitions"]:
        for field in ("publication", "publication_id", "eligibility"):
            partition.pop(field, None)
    manifest["parent_revision"] = "old-provider-snapshot"
    write_json(path / "manifest.json", manifest)
    report = read_json(path / "quality_report.json")
    report["manifest_sha256"] = sha256_file(path / "manifest.json")
    write_json(path / "quality_report.json", report)
    source.registry_path.unlink()
    owner = Settings(tmp_path / "owner", source.storage_root, tmp_path / "owner")
    peer = Settings(tmp_path / "peer", source.storage_root, tmp_path / "peer")
    index_feed_revisions(DataIndex(owner))
    old_path = owner.storage_root / "archives/old-provider"
    write_json(
        old_path / "manifest.json",
        {"schema_version": "old-provider", "revision": "old-provider-snapshot"},
    )
    native = {
        **row,
        "revision": "old-provider-snapshot",
        "parent_revision": None,
        "storage_kind": "legacy_reference",
        "path": str(old_path),
        "manifest_sha256": sha256_file(old_path / "manifest.json"),
        "authorization_scope": None,
    }
    with DataIndex(owner)._connect() as connection:
        columns = ",".join(native)
        marks = ",".join("?" for _ in native)
        connection.execute(
            f"INSERT INTO feed_revisions ({columns}) VALUES ({marks})",
            tuple(native.values()),
        )
    digest = sha256_file(path / "manifest.json")
    with pytest.raises(PermissionError):
        prices(owner, result["revision"], ["A"])
    assert any(
        item.code == "LEGACY_SCOPE_REQUIRED" for item in data_status(owner).issues
    )
    if not derive:
        write_yaml(
            owner.config_root / "data/access.yaml",
            {"feeds": {FEED: {"read": True, "derive": False}}},
        )
    grant_legacy_reference(
        owner,
        f"{FEED}@{result['revision']}",
        "合成旧工作区登记记录，仅限原用途",
        derive=derive,
    )
    frame = read_feed_frame(
        DataIndex(owner),
        FEED,
        result["revision"],
        symbols=["A"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
    )
    assert frame.close.tolist() == [1.0]
    if derive:
        assert prices(owner, result["revision"], ["A"]).close.tolist() == [1.0]
    else:
        with pytest.raises(PermissionError, match="derive"):
            prices(owner, result["revision"], ["A"])
    assert sha256_file(path / "manifest.json") == digest
    with pytest.raises(PermissionError):
        prices(peer, result["revision"], ["A"])

    if not derive:
        # 读取许可不能通过追加 B 被转存为具有派生权的新版本。
        with pytest.raises(PermissionError, match="derive"):
            publish(owner, rows("B"))
    else:
        child = publish(owner, rows("B"))
        assert prices(owner, child["revision"], ["A"]).close.tolist() == [1.0]
        grant_legacy_reference(
            owner, f"{FEED}@{result['revision']}", "合成用途变更：仅保留读取"
        )
        with pytest.raises(PermissionError, match="derive"):
            prices(owner, child["revision"], ["A"])
        assert read_feed_frame(
            DataIndex(owner),
            FEED,
            child["revision"],
            symbols=["A"],
            start="2026-12-01",
            end_exclusive="2026-12-02",
        ).close.tolist() == [1.0]


def test_one_day_session_close_and_known_calendar_edge(tmp_path):
    """单日收盘视图可用，已知日历年底缓冲不会越过未知年份。"""
    from datetime import UTC, datetime

    from qrs.data.quality.feed_validation import validate_batch

    settings = settings_at(tmp_path)
    result = publish(settings, rows(hour=16))
    panel = PITDataPanel(
        settings,
        PITPanelRequest(
            price_feed=f"{FEED}@{result['revision']}",
            symbols=["A"],
            start="2026-12-01",
            end_exclusive="2026-12-02",
            availability_policy="session_close",
        ),
    )
    assert panel.prices.close.tolist() == [1.0]
    csi = get_feed("csi.cn_index.1d.price", settings)
    stamp = pd.Timestamp("2026-12-31T07:00:00Z")
    frame = pd.DataFrame(
        dict(
            symbol=["000300.SSE"],
            timestamp=[stamp],
            available_at=[stamp],
            open=[10.0],
            high=[10.0],
            low=[10.0],
            close=[10.0],
            volume=[100.0],
        )
    )
    checked = validate_batch(
        csi, frame, csi.contract(), now=datetime(2027, 1, 1, tzinfo=UTC)
    )
    assert checked.timestamp.tolist() == [stamp]


def test_derive_revocation_blocks_warmup_and_prepared_references(tmp_path):
    """撤销派生用途后，预热、已准备引用及无范围的盘前任务均须拒绝。"""
    from qrs.data.assets.feed_references import read_feed_reference, reference_frame
    from qrs.data.instruments.warmup import daily_warmup
    from qrs.data.pipelines.feed_preparation import validate_parent_versions
    from qrs.io import write_yaml

    settings = settings_at(tmp_path)
    result = publish(settings, rows())
    reference, _ = reference_frame(
        DataIndex(settings), FEED, start="2026-12-01", end_exclusive="2026-12-02"
    )
    as_of = pd.Timestamp("2026-12-01T23:00:00Z").to_pydatetime()
    assert (
        len(
            daily_warmup(settings, f"{FEED}@{result['revision']}", ["A"], as_of=as_of)[
                0
            ]
        )
        == 1
    )
    assert len(read_feed_reference(DataIndex(settings), reference)) == 1
    pipeline = dict(pipeline_id=FEED, source_id="demo")
    parents = {FEED: result["revision"]}
    config = dict(dependencies=[FEED])
    validate_parent_versions(settings, pipeline, "2026-12-01", parents, config)
    write_yaml(
        settings.config_root / "data/access.yaml",
        dict(feeds={FEED: dict(derive=False)}),
    )
    with pytest.raises(PermissionError, match="derive"):
        daily_warmup(settings, f"{FEED}@{result['revision']}", ["A"], as_of=as_of)
    with pytest.raises(PermissionError, match="derive"):
        read_feed_reference(DataIndex(settings), reference)
    with pytest.raises(PermissionError, match="derive"):
        validate_parent_versions(settings, pipeline, "2026-12-01", parents, config)
    assert read_feed_frame(
        DataIndex(settings),
        FEED,
        result["revision"],
        symbols=["A"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
    ).close.tolist() == [1.0]


@pytest.mark.parametrize("stage, expected_requests", [("rate_limit", 0), ("retry", 1)])
def test_suspend_while_waiting_stops_next_http_request(
    tmp_path, monkeypatch, stage, expected_requests
):
    """限流或重试等待中停用，禁止后续HTTP发送，无关旧版继续可读。"""
    from datetime import UTC, datetime

    import requests

    from qrs.data.assets.access import acquisition_scope
    from qrs.data.pipelines.ops_store import DataOpsStore
    from qrs.data.transport import transport_policy

    settings = settings_at(tmp_path)
    old = publish(settings, rows())
    calls = []
    feed = "csi.cn_index.1d.price"

    def suspend(*args):
        """模拟等待期间维护者写入暂停决定。"""
        DataOpsStore(settings).record_source_decision(
            feed,
            "suspended",
            reason="合成停用",
            evidence=stage,
            decided_by="test",
            effective_at=datetime.now(UTC).isoformat(),
        )

    def send(self, request, **kwargs):
        """第一请求返回可重试错误，后续发送会被权限检查阻止。"""
        calls.append(request.url)
        response = requests.Response()
        response.status_code = 503
        response._content = b"temporary"
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    with transport_policy.build_http_session("csi", settings) as session:
        monkeypatch.setattr(
            session, "_take_token", suspend if stage == "rate_limit" else lambda: None
        )
        monkeypatch.setattr(transport_policy.time, "sleep", suspend)
        with acquisition_scope(settings, feed, ["000300.SSE"]):
            with pytest.raises(PermissionError, match="suspended"):
                session.get("https://www.csindex.com.cn/csindex-home/perf/index-perf")
    assert len(calls) == expected_requests
    assert prices(settings, old["revision"], ["A"]).close.tolist() == [1.0]


def test_preparation_rejects_growth_of_dynamic_comparison_pool(tmp_path, monkeypatch):
    """比较全集随来源变化时，新增未入选成员也须推翻旧候选。"""
    import subprocess

    from qrs.data.pipelines.feed_preparation import prepare_feed

    settings = settings_at(tmp_path)
    parent = get_feed("massive.us_security_master.1d", settings)

    def member(symbol):
        """新增目标日的有效成员，保留真实来源合同。"""
        return merge_feed(
            settings,
            parent.feed_id,
            pd.DataFrame(
                dict(
                    symbol=[symbol],
                    timestamp=[pd.Timestamp("2026-12-01T05:00:00Z")],
                    available_at=[pd.Timestamp("2026-12-01T05:00:00Z")],
                    active=[True],
                )
            ),
            parent.contract(),
            eligibility="research",
        )

    member("A")

    def grow(*args, **kwargs):
        """盘前计算中发现比较全集还有一个当时有效成员。"""
        member("B")
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", grow)
    config = dict(
        dependencies=[parent.feed_id],
        prepare_command=["{python}", "{target}"],
        dependency_scopes={
            parent.feed_id: dict(
                symbols=None, start="2026-12-01", end_exclusive="2026-12-02"
            )
        },
    )
    with pytest.raises(ValueError, match="依赖范围已换版"):
        prepare_feed(
            settings, dict(pipeline_id=FEED, source_id="demo"), "2026-12-01", config
        )


def test_cn_execution_rejected_before_experiment_is_registered(tmp_path, monkeypatch):
    """策略声称兼容中国市场时，登记仍须核对现有撮合适配范围。"""
    from qrs.experiment.definition import service
    from qrs.experiment.definition.index import Registry
    from qrs.io import write_yaml
    from qrs.strategy.definition.registry import get_strategy

    settings = settings_at(tmp_path)
    feed = get_feed("csi.cn_index.1d.price", settings)
    frame = rows("000300.SSE")
    frame["timestamp"] = pd.Timestamp("2026-12-01T07:00:00Z")
    frame["available_at"] = pd.Timestamp("2026-12-01T08:00:00Z")
    result = merge_feed(
        settings, feed.feed_id, frame, feed.contract(), eligibility="research"
    )
    definition, implementation, parameters = get_strategy("equal_weight_buy_hold")
    definition = definition.model_copy(
        update={
            "compatibility": definition.compatibility.model_copy(
                update={"markets": ["cn_index"]}
            )
        }
    )
    monkeypatch.setattr(
        service,
        "get_strategy",
        lambda identity: (definition, implementation, parameters),
    )
    path = tmp_path / "unsupported-cn.yaml"
    write_yaml(
        path,
        dict(
            name="unsupported-cn-native",
            hypothesis="未验证中国市场执行规则时拒绝登记",
            description="合成沪深300价格指数用于核对登记边界，不证明可交易股票、交易费用或持仓收益。",
            strategy_id="equal_weight_buy_hold",
            engine="vnpy",
            mode="backtest",
            data=dict(
                feed_id=feed.feed_id,
                revision=result["revision"],
                symbols=["000300.SSE"],
                start="2026-12-01",
                end_exclusive="2026-12-02",
                price_adjustment="none",
            ),
            portfolio=dict(capital=100000, gross_exposure=0.8),
            cost=dict(commission_rate=0.0005, slippage=0.01),
            execution=dict(contract_size=1, price_tick=0.01),
        ),
    )
    with pytest.raises(ValueError, match="仅实现美股总回报日线"):
        service.register_experiment(settings, Registry(settings), path)
    assert not list(settings.experiments_root.glob("*/experiment.yaml"))


def test_independent_margin_days_do_not_license_continuous_study(tmp_path):
    """离散日报可以合并，冻结为连续窗口时必须拒绝漏报。"""
    settings = settings_at(tmp_path)
    feed = get_feed("sse.cn_margin.1d.report", settings)
    table = rows("600001.SSE", ("2026-12-01", "2026-12-03"))
    table["timestamp"] = pd.to_datetime(["2026-12-01", "2026-12-03"]).tz_localize(
        "Asia/Shanghai"
    )
    result = merge_feed(settings, feed.feed_id, table, feed.contract())
    with pytest.raises(ValueError, match="未完整覆盖"):
        read_feed_frame(
            DataIndex(settings),
            feed.feed_id,
            result["revision"],
            symbols=["600001.SSE"],
            start="2026-12-01",
            end_exclusive="2026-12-04",
        )
    with pytest.raises(ValueError, match="MISSING_SESSIONS"):
        publish(settings, rows(days=("2026-12-01", "2026-12-03")))
