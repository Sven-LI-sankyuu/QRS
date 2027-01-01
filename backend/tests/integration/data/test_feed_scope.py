"""验证白名单变化、共同授权追加、目录投影和动态派生缓存的权限边界。"""

from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest
from support.feed_fixtures import FEED, publish, rows, settings_at

from qrs.config import Settings
from qrs.data.assets.feed_evidence import feed_manifest
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines.daily_collection import collect_daily
from qrs.data.query.data_feeds import DataFeedQuery
from qrs.data.query.data_operations import DataOperationsQuery
from qrs.data.query.data_status import data_status
from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest
from qrs.io import write_yaml


def restrict(settings, symbols, *, shared=None):
    """原子更新本工作区许可，保持其他工作区与原件不变。"""
    rule = dict(symbols=symbols)
    if shared:
        rule["share_scope"] = shared
    write_yaml(settings.config_root / "data/access.yaml", dict(feeds={FEED: rule}))


def read(settings, revision, symbols, *, end="2026-12-03"):
    """通过正式入口读取实际返回的证券和值。"""
    return read_feed_frame(
        DataIndex(settings),
        FEED,
        revision,
        symbols=symbols,
        start="2026-12-01",
        end_exclusive=end,
        fixed_membership=False,
    )


def test_narrow_scope_keeps_one_head_and_filters_before_preview(tmp_path):
    """只许 B 时样本和计数只含 B，恢复许可后仍有原 A 与新 B。"""
    s = settings_at(tmp_path)
    first = publish(s, pd.concat([rows("A"), rows("B")], ignore_index=True))
    restrict(s, ["B"])
    query = DataFeedQuery(s, DataIndex(s))
    detail = query.detail(FEED)
    assert detail["subjects"]["items"] == ["B"]
    assert detail["subjects"]["total"] == detail["current"]["subject_count"] == 1
    assert detail["current"]["row_count"] == 1
    assert {r["symbol"] for r in detail["sample"]} == {"B"}
    assert detail["runs"] == []
    assert DataOperationsQuery(s, DataIndex(s)).runs()["total"] == 0
    calls = []

    def fetch(symbol, first, end):
        """只获取本次有权限且确实缺失的交易日。"""
        calls.append((symbol, first, end))
        return rows(symbol, day="2026-12-02", value=2), {"fixture": True}

    result = collect_daily(
        s,
        FEED,
        ["B"],
        date(2026, 12, 2),
        date(2026, 12, 3),
        fetch,
        eligibility="research",
    )
    assert len(calls) == 1
    current = feed_manifest(feed_version(DataIndex(s), FEED))
    assert current["parent_revision"] == first["revision"]
    assert query.detail(FEED)["current"]["row_count"] == 2
    assert DataOperationsQuery(s, DataIndex(s)).runs()["total"] == 2
    restrict(s, ["A", "B"])
    actual = read(s, result["revision"], ["A", "B"])
    assert list(zip(actual.symbol, actual.close, strict=True)) == [
        ("A", 1),
        ("B", 1),
        ("B", 2),
    ]


def test_shared_group_interleaves_without_regranting_other_symbol(tmp_path):
    """同组两工作区分别只许一个证券，交错追加仍沿共同发布序列。"""
    a = Settings(tmp_path / "a", tmp_path / "pool", tmp_path / "a")
    b = Settings(tmp_path / "b", tmp_path / "pool", tmp_path / "b")
    for s, symbol in [(a, "A"), (b, "B")]:
        s.ensure_directories()
        restrict(s, [symbol], shared="approved-fixture")
    first = publish(a, rows("A"))
    second = publish(b, rows("B"))
    third = publish(a, rows("A", day="2026-12-02", value=3))
    assert (
        feed_manifest(feed_version(DataIndex(a), FEED))["parent_revision"]
        == second["revision"]
    )
    assert read(b, third["revision"], ["B"]).close.tolist() == [1]
    with pytest.raises(PermissionError):
        read(b, third["revision"], ["A"])
    for s, symbol in [(a, "A"), (b, "B")]:
        detail = DataFeedQuery(s, DataIndex(s)).detail(FEED)
        assert detail["subjects"]["items"] == [symbol]
        assert {r["symbol"] for r in detail["sample"]} == {symbol}
    assert read(a, first["revision"], ["A"], end="2026-12-02").close.tolist() == [1]


def test_symbol_search_keeps_published_source_with_empty_authorized_intersection(
    tmp_path,
):
    """A 源只获准 B 时仍显示已发布身份，反查 B 没有历史命中。"""
    s = settings_at(tmp_path)
    first = publish(s, rows("A"))
    restrict(s, ["B"])
    status = data_status(s, symbol="B")
    source = next(v for v in status.available if v.feed_id == FEED)
    assert source.revision == first["revision"] and source.subject_count == 0
    assert not any(v.feed_id == FEED for v in status.unpublished)
    assert status.symbol_matches == []
    assert DataFeedQuery(s, DataIndex(s)).detail(FEED)["sample"] == []


def test_cached_dynamic_report_retains_unselected_comparison_members(tmp_path):
    """动态聚合 A+B=8 预热后撤销 B，缓存报告须拒绝，A 独立读取仍可用。"""
    from qrs.data.universe.pit import build_pit_universe_from_table
    from qrs.factor.query.factor_query import FactorQuery, factor_report_scope

    s = settings_at(tmp_path)
    source = publish(s, pd.concat([rows("A"), rows("B", value=7)], ignore_index=True))
    members = pd.DataFrame(
        [
            dict(
                symbol=k,
                entity_id="issuer-" + k,
                effective_from="2026-11-02",
                effective_to=None,
                status="active",
                delisted_at=None,
                delisting_return=None,
                source_revision="v1",
                available_at="2026-11-02T00:00:00Z",
            )
            for k in ["A", "B"]
        ]
    )
    _, u = build_pit_universe_from_table(s, "both", members)
    request = PITPanelRequest(
        price_feed=FEED + "@" + source["revision"],
        universe="both@" + u["revision"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
        decision_at=pd.Timestamp("2026-12-01 20:00", tz="America/New_York"),
    )
    panel = PITDataPanel(s, request)
    total = panel.prices.close.sum()
    assert total == 8
    run = tmp_path / "run"
    write_yaml(
        run / "run.yaml",
        dict(resolved_config=dict(pit_panel=request.model_dump(mode="json"))),
    )
    q = FactorQuery(s, SimpleNamespace(get_run_path=lambda _: run))
    q.run_factor_metrics = lambda _: dict(portfolio_total=total)
    with factor_report_scope():
        assert q._factor_report("demo")["portfolio_total"] == 8
        restrict(s, ["A"])
        with pytest.raises(PermissionError):
            q._factor_report("demo")
        with pytest.raises(PermissionError):
            _ = panel.prices
    assert read(s, source["revision"], ["A"], end="2026-12-02").close.tolist() == [1]


def test_permission_change_during_read_prevents_return(tmp_path, monkeypatch):
    """开始核验后撤权，已解码的值也不得返回调用方。"""
    from qrs.data.assets import feed_read

    s = settings_at(tmp_path)
    result = publish(s, rows("A"))
    original = feed_read.read_partition

    def revoked(*args, **kwargs):
        """在真实读取结束、外层返回之前撤销当前权限。"""
        frame = original(*args, **kwargs)
        restrict(s, ["B"])
        return frame

    monkeypatch.setattr(feed_read, "read_partition", revoked)
    with pytest.raises(PermissionError, match="读取期间"):
        read(s, result["revision"], ["A"], end="2026-12-02")


def test_concurrent_commit_is_rechecked_before_publication(tmp_path):
    """下载期间其他写入补齐同一天时，保留已提交事实且不增加重复版本。"""
    s = settings_at(tmp_path)
    first = publish(s, rows("A"))
    committed = []

    def fetch(symbol, first, end):
        """在返回响应前通过独立正式入口提交另一份已审计事实。"""
        committed.append(publish(s, rows("A", day="2026-12-02", value=9)))
        return rows("A", day="2026-12-02", value=2), {"fixture": "unused response"}

    result = collect_daily(s, FEED, ["A"], date(2026, 12, 2), date(2026, 12, 3), fetch)
    assert result["revision"] == committed[0]["revision"]
    assert result["revision"] != first["revision"]
    assert read(s, result["revision"], ["A"]).close.tolist() == [1, 9]
    assert (
        len(DataFeedQuery(s, DataIndex(s)).revisions(history=True, feed_id=FEED)) == 2
    )


def test_legacy_scope_that_cannot_be_preserved_stops_before_fetch(tmp_path):
    """旧版缺少可隔离批次证据且包含未获准范围时，新增请求计数为零。"""
    from pathlib import Path

    from qrs.io import read_json, sha256_file, write_json

    s = settings_at(tmp_path)
    publish(s, pd.concat([rows("A"), rows("B")], ignore_index=True))
    index = DataIndex(s)
    row = feed_version(index, FEED)
    path = Path(row["path"])
    manifest = read_json(path / "manifest.json")
    manifest.pop("fact_batches")
    manifest.pop("publication_id")
    for entry in manifest["partitions"]:
        for field in ("publication", "publication_id", "eligibility"):
            entry.pop(field, None)
    write_json(path / "manifest.json", manifest)
    digest = sha256_file(path / "manifest.json")
    report = read_json(path / "quality_report.json")
    report["manifest_sha256"] = digest
    write_json(path / "quality_report.json", report)
    with index._connect() as db:
        db.execute(
            "UPDATE feed_revisions SET manifest_sha256=? WHERE feed_id=?",
            (digest, FEED),
        )
    restrict(s, ["B"])
    calls = []

    def fetch(*args):
        """遇到未通过发布预检的任务时不得执行。"""
        calls.append(args)
        raise AssertionError("must not fetch")

    with pytest.raises(PermissionError, match="旧"):
        collect_daily(s, FEED, ["B"], date(2026, 12, 2), date(2026, 12, 3), fetch)
    assert calls == []


def test_renamed_workspace_uses_original_data_without_machine_identity(tmp_path):
    """只用名称找回原数据和作业，沿用当前证券范围。"""
    from dataclasses import replace

    from qrs.data.assets.access import authorization_scope
    from qrs.io import write_json

    old, new = tmp_path / "work", tmp_path / "local"
    s = Settings(tmp_path / "backend", tmp_path / "pool", old)
    s.ensure_directories()
    restrict(s, ["A"])
    first = publish(s, rows("A"))
    identity = authorization_scope(s, FEED)
    old.rename(new)
    moved = replace(s, workspace_root=new)
    path = s.storage_root / "data_workspaces.json"
    write_json(path, {str(old): {"destination": str(new)}})
    before = path.read_bytes()
    assert authorization_scope(moved, FEED) == identity
    assert read(moved, first["revision"], ["A"]).close.tolist() == [1]
    second = publish(moved, rows("A", day="2026-12-02", value=2))
    assert read(moved, second["revision"], ["A"]).close.tolist() == [1, 2]
    assert DataOperationsQuery(moved, DataIndex(moved)).runs()["total"] == 2
    outsider = replace(moved, workspace_root=tmp_path / "other")
    restrict(outsider, ["A"])
    assert DataOperationsQuery(outsider, DataIndex(outsider)).runs()["total"] == 0
    with pytest.raises(PermissionError):
        read(outsider, first["revision"], ["A"])
    restrict(moved, ["B"])
    with pytest.raises(PermissionError):
        read(moved, second["revision"], ["A"])
    assert path.read_bytes() == before


def test_name_change_during_read_prevents_return(tmp_path, monkeypatch):
    """取数期间若配置指向另一批数据，禁止把两次读取拼到一起。"""
    from qrs.data.assets import feed_read
    from qrs.io import write_json

    s = settings_at(tmp_path)
    old = publish(s, rows("A"))
    prior = feed_read.read_partition

    def redirect(*args, **kwargs):
        """用新的归属映射打断本次读取。"""
        rows_read = prior(*args, **kwargs)
        write_json(
            s.storage_root / "data_workspaces.json",
            {str(tmp_path / "different"): {"destination": str(s.workspace_root)}},
        )
        return rows_read

    monkeypatch.setattr(feed_read, "read_partition", redirect)
    with pytest.raises(PermissionError, match="读取期间"):
        read(s, old["revision"], ["A"], end="2026-12-02")
