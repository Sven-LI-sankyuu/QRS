"""从正式精确引用验证原生归属、派生父版撤权及同请求报告缓存。"""

from types import SimpleNamespace

import pytest

from qrs.config import Settings
from qrs.data.assets.access import authorization_scope, grant_legacy_reference
from qrs.data.assets.paths import resolve_dataset
from qrs.data.assets.reference_access import check_dataset_access, native_access_key
from qrs.factor.query.factor_query import FactorQuery, factor_report_scope
from qrs.io import sha256_file, write_json, write_yaml


def workspace(root, name, storage):
    """独立配置与同一存储明确分离。"""
    owner = root / name
    settings = Settings(owner, storage, owner)
    settings.ensure_directories()
    return settings


def native(settings, dataset, *, parents=None, scoped=True):
    """发布只有元数据的不可变原生样本，实际访问不依赖供应商解析器。"""
    path = settings.data_sources_root / "derived/datasets" / dataset / "revisions/r1"
    path.mkdir(parents=True)
    manifest = dict(
        source_id="derived", dataset_id=dataset, revision="r1", parents=parents or {}
    )
    if scoped:
        manifest["authorization_scope"] = authorization_scope(
            settings, native_access_key("derived", dataset)
        )
    write_json(path / "manifest.json", manifest)
    write_json(
        path / "quality_report.json",
        dict(manifest_sha256=sha256_file(path / "manifest.json")),
    )
    return path


def test_native_scope_and_exact_legacy_purposes(tmp_path):
    """其他工作区无权读取；逐版只读迁移不授予派生或相同版本名的其他数据集。"""
    a = workspace(tmp_path, "a", tmp_path / "pool")
    b = workspace(tmp_path, "b", tmp_path / "pool")
    native(a, "owned")
    assert resolve_dataset(a, "derived", "owned", "r1").is_dir()
    with pytest.raises(PermissionError, match="其他授权"):
        resolve_dataset(b, "derived", "owned", "r1")
    native(a, "old", scoped=False)
    native(a, "other", scoped=False)
    with pytest.raises(PermissionError, match="旧版本"):
        resolve_dataset(a, "derived", "old", "r1")
    grant_legacy_reference(
        a, "native:derived/old@r1", "synthetic owner read permission"
    )
    assert resolve_dataset(a, "derived", "old", "r1").is_dir()
    for s, dataset, operation in [
        (a, "old", "derive"),
        (a, "other", "read"),
        (b, "old", "read"),
    ]:
        with pytest.raises(PermissionError):
            check_dataset_access(s, "derived", dataset, "r1", operation)


@pytest.mark.parametrize("operation", ["read", "derive"])
def test_derived_parent_revocation_and_digest(tmp_path, operation):
    """派生值与冻结引用均追查原父版；篡改父清单不会继承旧审计。"""
    s = workspace(tmp_path, "a", tmp_path / "pool")
    parent = native(s, "raw")
    native(
        s,
        "child",
        parents={
            "input": dict(
                source_id="derived",
                dataset_id="raw",
                revision="r1",
                manifest_sha256=sha256_file(parent / "manifest.json"),
            )
        },
    )
    assert (
        check_dataset_access(s, "derived", "child", "r1", operation)["revision"] == "r1"
    )
    write_yaml(
        s.config_root / "data/access.yaml",
        {"feeds": {"native:derived/raw": {"derive": False}}},
    )
    with pytest.raises(PermissionError, match="derive"):
        check_dataset_access(s, "derived", "child", "r1", operation)
    write_yaml(s.config_root / "data/access.yaml", {"feeds": {}})
    with (parent / "manifest.json").open("a") as handle:
        handle.write(" ")
    with pytest.raises(ValueError, match="摘要"):
        check_dataset_access(s, "derived", "child", "r1", operation)


def test_cached_factor_report_rechecks_frozen_parent(tmp_path, monkeypatch):
    """同一请求命中报告缓存仍须拒绝撤权；不受影响的数据继续可读。"""
    s = workspace(tmp_path, "a", tmp_path / "pool")
    native(s, "raw")
    native(s, "unrelated")
    run = tmp_path / "run"
    run.mkdir()
    write_yaml(
        run / "run.yaml",
        {
            "resolved_config": {
                "data": {"source_id": "derived", "dataset_id": "raw", "revision": "r1"}
            }
        },
    )
    query = FactorQuery(s, SimpleNamespace(get_run_path=lambda _: run))
    monkeypatch.setattr(query, "run_factor_metrics", lambda _: {"value": 123})
    with factor_report_scope():
        assert query._factor_report("run") == {"value": 123}
        write_yaml(
            s.config_root / "data/access.yaml",
            {"feeds": {"native:derived/raw": {"read": False}}},
        )
        with pytest.raises(PermissionError, match="read"):
            query._factor_report("run")
        assert resolve_dataset(s, "derived", "unrelated", "r1").is_dir()


def test_one_operation_verifies_native_evidence_once(tmp_path, monkeypatch):
    """原质量报告和迁移摘要共用一次读取，下一次操作重新核验。"""
    from pathlib import Path

    from qrs.data.assets.feed_evidence import read_operation

    s = workspace(tmp_path, "a", tmp_path / "pool")
    path = native(s, "raw")
    write_yaml(
        s.config_root / "data/access.yaml",
        dict(
            feeds={
                "native:derived/raw": dict(
                    legacy_grants={
                        "r1": dict(
                            evidence="synthetic exact manifest",
                            derive=True,
                            manifest_sha256=sha256_file(path / "manifest.json"),
                        )
                    }
                )
            }
        ),
    )
    opened = []
    original = Path.open

    def observe(file, *args, **kwargs):
        """记录真实文件打开，不替换摘要或权限检查。"""
        if file == path / "manifest.json":
            opened.append(file)
        return original(file, *args, **kwargs)

    @read_operation
    def consume():
        """一次消费中两处核验同一精确父引用。"""
        for _ in range(2):
            assert (
                check_dataset_access(s, "derived", "raw", "r1", "derive")["revision"]
                == "r1"
            )

    monkeypatch.setattr(Path, "open", observe)
    consume()
    assert len(opened) == 1
    consume()
    assert len(opened) == 2


@pytest.mark.parametrize("retain_other_day", [False, True])
def test_current_values_do_not_depend_on_replaced_native_facts(
    tmp_path, retain_other_day
):
    """原件撤权后，新原件的当前值可读，旧日和包含前值的冻结资产仍拒绝。"""
    import pandas as pd
    from support.feed_fixtures import FEED, publish, rows, settings_at

    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.assets.index import DataIndex

    s = settings_at(tmp_path)
    for name in ["raw-before", "raw-after"]:
        native(s, name)
    initial = [rows("A", day="2026-12-02")]
    if retain_other_day:
        initial.append(rows("A", day="2026-12-01"))
    publish(
        s,
        pd.concat(initial, ignore_index=True),
        source_refs=[dict(source_id="derived", dataset_id="raw-before", revision="r1")],
    )
    latest = publish(
        s,
        rows("A", day="2026-12-02", value=2, hour=23),
        accept_historical_revision=True,
        source_refs=[dict(source_id="derived", dataset_id="raw-after", revision="r1")],
    )
    write_yaml(
        s.config_root / "data/access.yaml",
        dict(feeds={"native:derived/raw-before": dict(derive=False)}),
    )
    result = read_feed_frame(
        DataIndex(s),
        FEED,
        latest["revision"],
        symbols=["A"],
        start="2026-12-02",
        end_exclusive="2026-12-03",
        require_research=True,
    )
    assert result.close.tolist() == [2]
    with pytest.raises(PermissionError):
        resolve_dataset(s, "data_feed", FEED, latest["revision"])


def test_canonical_copy_rechecks_native_origin(tmp_path):
    """已转标准源的事实仍受显式原生父版的派生许可约束。"""
    import pandas as pd

    from qrs.data.assets.feed_merge import merge_feed
    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.assets.feeds import get_feed
    from qrs.data.assets.index import DataIndex

    s = workspace(tmp_path, "a", tmp_path / "pool")
    native(s, "raw")
    feed = "demo.us_equity.1d.raw"
    frame = pd.DataFrame(
        dict(
            symbol=["A"],
            timestamp=[pd.Timestamp("2026-12-01T21:00Z")],
            available_at=[pd.Timestamp("2026-12-01T21:01Z")],
            open=[1.0],
            high=[1.0],
            low=[1.0],
            close=[1.0],
            volume=[100.0],
        )
    )
    result = merge_feed(
        s,
        feed,
        frame,
        get_feed(feed, s).contract(),
        eligibility="research",
        source_refs=[dict(source_id="derived", dataset_id="raw", revision="r1")],
    )
    request = dict(symbols=["A"], start="2026-12-01", end_exclusive="2026-12-02")
    assert len(read_feed_frame(DataIndex(s), feed, result["revision"], **request)) == 1
    write_yaml(
        s.config_root / "data/access.yaml",
        {"feeds": {"native:derived/raw": {"derive": False}}},
    )
    with pytest.raises(PermissionError, match="derive"):
        read_feed_frame(DataIndex(s), feed, result["revision"], **request)


def test_cached_panel_report_checks_auxiliary_subject_namespace(tmp_path, monkeypatch):
    """股票面板中的宏观主体沿用序列身份，不能用股票代码跳过父版撤权。"""
    import pandas as pd
    from support.feed_fixtures import FEED, publish, rows, settings_at

    from qrs.data.assets.feed_merge import merge_feed
    from qrs.data.assets.feeds import get_feed
    from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest

    s = settings_at(tmp_path)
    native(s, "macro-origin")
    price = publish(s, rows())
    macro_id = "fred.us_macro"
    macro = merge_feed(
        s,
        macro_id,
        pd.DataFrame(
            dict(
                symbol=["FEDFUNDS"],
                timestamp=[pd.Timestamp("2026-11-01T00:00Z")],
                available_at=[pd.Timestamp("2026-11-02T12:00Z")],
                record_id=["2026-11"],
                value=[4.5],
            )
        ),
        get_feed(macro_id, s).contract(),
        eligibility="research",
        source_refs=[
            dict(source_id="derived", dataset_id="macro-origin", revision="r1")
        ],
    )
    request = PITPanelRequest(
        price_feed=FEED + "@" + price["revision"],
        macro_feed=macro_id + "@" + macro["revision"],
        symbols=["A"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
    )
    panel = PITDataPanel(s, request)
    assert panel.macro.value.tolist() == [4.5]
    run = tmp_path / "run"
    run.mkdir()
    write_yaml(
        run / "run.yaml",
        dict(resolved_config=dict(pit_panel=request.model_dump(mode="json"))),
    )
    query = FactorQuery(s, SimpleNamespace(get_run_path=lambda _: run))
    monkeypatch.setattr(query, "run_factor_metrics", lambda _: {"value": 4.5})
    with factor_report_scope():
        assert query._factor_report("run") == {"value": 4.5}
        write_yaml(
            s.config_root / "data/access.yaml",
            dict(feeds={"native:derived/macro-origin": dict(derive=False)}),
        )
        with pytest.raises(PermissionError, match="derive"):
            query._factor_report("run")
        with pytest.raises(PermissionError, match="derive"):
            _ = panel.macro


def test_nested_acquisition_rechecks_each_scope(tmp_path):
    """标准源与原生数据集同时约束同一请求，内层范围不覆盖外层撤权。"""
    from qrs.data.assets.access import acquisition_scope, check_current_acquisition

    s = workspace(tmp_path, "a", tmp_path / "pool")
    with acquisition_scope(s, "demo.us_equity.1d.raw", ["A"]):
        with acquisition_scope(s, "native:derived/raw", ["A"]):
            check_current_acquisition()
            write_yaml(
                s.config_root / "data/access.yaml",
                {"feeds": {"demo.us_equity.1d.raw": {"acquire": False}}},
            )
            with pytest.raises(PermissionError, match="acquire"):
                check_current_acquisition()


def test_macro_export_requires_derivation_before_output(tmp_path):
    """只读宏观来源仍可定位，计算导出在创建结果目录前拒绝。"""
    from datetime import UTC, datetime

    from qrs.data.assets.contracts import FredResearchRef
    from qrs.data.research.fred_state import export_states

    s = workspace(tmp_path, "a", tmp_path / "pool")
    parent = s.data_sources_root / "fred/datasets/macro/revisions/r1"
    parent.mkdir(parents=True)
    write_json(
        parent / "manifest.json",
        dict(
            source_id="fred",
            dataset_id="macro",
            revision="r1",
            authorization_scope=authorization_scope(s, "native:fred/macro"),
            request={"query": {"kind": "fred_history"}},
        ),
    )
    write_json(
        parent / "quality_report.json",
        dict(manifest_sha256=sha256_file(parent / "manifest.json")),
    )
    write_yaml(
        s.config_root / "data/access.yaml",
        {"feeds": {"native:fred/macro": {"derive": False}}},
    )
    assert resolve_dataset(s, "fred", "macro", "r1") == parent
    ref = FredResearchRef(
        dataset_id="macro",
        revision="r1",
        series_ids=["DGS10"],
        decision_times=[datetime(2026, 12, 1, tzinfo=UTC)],
    )
    output = tmp_path / "output"
    with pytest.raises(PermissionError, match="derive"):
        export_states(s, ref, output)
    assert not output.exists()
