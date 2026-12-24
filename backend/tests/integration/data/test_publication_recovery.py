"""验证目录提交与索引登记分离时的恢复、去重和原审计保护。"""

import pytest
from support.feed_fixtures import FEED, publish, rows, settings_at

from qrs.data.assets import feed_index
from qrs.data.assets.feed_merge import feed_root
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.io import read_json, write_json


def test_committed_directory_recovers_before_next_append(tmp_path, monkeypatch):
    """B目录已提交而登记失败时，C必须继承恢复后的B，重试不重复发布。"""
    settings = settings_at(tmp_path)
    first = publish(settings, rows("A"))
    original = feed_index.register_revision
    with monkeypatch.context() as patch:
        patch.setattr(
            feed_index,
            "register_revision",
            lambda *args: (_ for _ in ()).throw(RuntimeError("after rename")),
        )
        with pytest.raises(RuntimeError, match="after rename"):
            publish(settings, rows("B"))
    registry = DataIndex(settings)
    with pytest.raises(ValueError, match="RECOVERY_REQUIRED"):
        feed_index.feed_version(registry, FEED)
    assert (
        feed_index.feed_version(registry, FEED, first["revision"])["revision"]
        == first["revision"]
    )
    third = publish(settings, rows("C"))
    count = len(list((feed_root(settings, FEED) / "revisions").glob("*/manifest.json")))
    retry = publish(settings, rows("B"))
    assert retry["idempotent"] and retry["revision"] == third["revision"]
    assert (
        len(list((feed_root(settings, FEED) / "revisions").glob("*/manifest.json")))
        == count
        == 3
    )
    frame = read_feed_frame(
        registry,
        FEED,
        third["revision"],
        symbols=["A", "B", "C"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
    )
    assert set(frame.symbol) == {"A", "B", "C"}
    feed_index.index_feed_revisions(registry)
    assert feed_index.feed_version(registry, FEED)["revision"] == third["revision"]
    assert original is feed_index.register_revision


@pytest.mark.parametrize("existing_index", [True, False])
def test_rebuild_rejects_changed_manifest_without_overwriting_index(
    tmp_path, existing_index
):
    """清单改行数但未有原质量报告支持时，空库和既有索引均拒绝重建。"""
    settings = settings_at(tmp_path)
    published = publish(settings, rows())
    registry = DataIndex(settings)
    before = registry._rows("SELECT * FROM feed_revisions")
    if not existing_index:
        with registry._connect() as connection:
            connection.execute("DELETE FROM feed_revisions")
        before = []
    path = (
        feed_root(settings, FEED)
        / "revisions"
        / published["revision"]
        / "manifest.json"
    )
    manifest = read_json(path)
    manifest["row_count"] = 9
    write_json(path, manifest)
    with pytest.raises(ValueError, match="质量报告"):
        feed_index.index_feed_revisions(registry)
    assert registry._rows("SELECT * FROM feed_revisions") == before
