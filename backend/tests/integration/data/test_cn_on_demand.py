"""通过可计数响应验证指数和完整快照，合成样本可独立分发。"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from qrs.config import Settings
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.index import DataIndex
from qrs.data.quality.feed_validation import snapshot_difference
from qrs.data.query.market_breadth import market_breadth
from qrs.data.sources.cn.tencent import breadth
from qrs.io import read_json, sha256_file


def test_overlap_depends_on_the_published_observation():
    """同一对原件用于涨跌家数和涨速排名时，冲突判定必须随用途改变。"""
    before = dict(code="A", change="1", speed="1.05", note=None)
    after = dict(code="A", change="1.00", speed="0.42", label=None)
    fields = {"code": None, "change": float}
    diff = snapshot_difference(before, after, required_fields=fields)
    assert diff["fields"] == ["change", "label", "note", "speed"]
    assert diff["conflicting_fields"] == []
    assert "note" in diff["before"] and "note" not in diff["after"]
    assert "label" not in diff["before"] and "label" in diff["after"]
    ranking = snapshot_difference(
        before, after, required_fields={**fields, "speed": float}
    )
    assert ranking["conflicting_fields"] == ["speed"]
    assert snapshot_difference(before, before, required_fields=fields) is None
    typed = snapshot_difference(
        {"flag": 1}, {"flag": True}, required_fields={"flag": None}
    )
    assert typed["conflicting_fields"] == ["flag"]
    with pytest.raises(ValueError, match="必需字段"):
        snapshot_difference(before, after, required_fields={})
    with pytest.raises(ValueError, match="缺少必需字段"):
        snapshot_difference(before, before, required_fields={"price": float})


class Response:
    """模拟受控原始HTTP响应。"""

    def __init__(self, data):
        """序列化原件。"""
        self.content = json.dumps(data).encode()

    def __enter__(self):
        """打开响应。"""
        return self

    def __exit__(self, *args):
        """关闭响应。"""

    def raise_for_status(self):
        """本例响应HTTP成功。"""


class Session:
    """按offset响应两页合成记录，并注入失败模式。"""

    def __init__(self, mode, settings):
        """保存响应模式和请求计数。"""
        self.calls = []
        self.mode = mode
        self.settings = settings
        self.records = [
            dict(
                code=f"sh{600000 + i}",
                stock_type="GP-A",
                state="S" if i == 0 else "",
                zxj="10",
                zd="1" if i % 2 else "-1",
                speed="0",
            )
            for i in range(202)
        ]
        self.records[160].update(code="bj920001", stock_type="GP", speed="1.05")

    def __enter__(self):
        """打开会话。"""
        return self

    def __exit__(self, *args):
        """关闭会话。"""

    def get(self, url, *, params, **kwargs):
        """第二页允许注入缺页、冲突、错范围及中途退场。"""
        offset = params["offset"]
        self.calls.append(offset)
        page = [dict(item) for item in self.records[offset : offset + 200]]
        if offset and self.mode == "missing":
            page.pop()
        if offset and self.mode in {"stock_type", "state", "zxj", "zd"}:
            page[0][self.mode] = {
                "stock_type": "GP-A",
                "state": "S",
                "zxj": "11",
                "zd": "-2",
            }[self.mode]
            page[0]["speed"] = "0.42"
        if offset and self.mode == "nonstat":
            page[0]["speed"] = "0.42"
        if offset and self.mode == "absent":
            del page[0]["state"]
        if offset and self.mode == "scope":
            page[-1]["stock_type"] = "GP"
        if offset and self.mode == "code":
            page[0]["code"] = "bj920002"
        if offset and self.mode == "moving":
            page.reverse()
        if (self.mode == "retire" and offset == 0) or (
            self.mode == "suspend_last" and offset == 160
        ):
            from qrs.data.pipelines.ops_store import DataOpsStore

            DataOpsStore(self.settings).record_source_decision(
                breadth.FEED_ID,
                "retired" if self.mode == "retire" else "suspended",
                reason="合成退场",
                evidence="fixture",
                decided_by="test",
                effective_at=datetime.now(UTC).isoformat(),
            )
        return Response(
            dict(
                code=0,
                data=dict(offset=offset, total=len(self.records), rank_list=page),
            )
        )


@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "nonstat",
        "missing",
        "code",
        "stock_type",
        "state",
        "zxj",
        "zd",
        "moving",
        "absent",
        "scope",
        "retire",
        "suspend_last",
    ],
)
def test_atomic_snapshot_and_reuse(tmp_path, monkeypatch, mode):
    """完整成功才发布，失败保留原件；同批重复调用零出网。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    session = Session(mode, settings)
    monkeypatch.setattr(breadth, "build_http_session", lambda *args: session)

    class FixedDatetime(datetime):
        """固定盘后观察时钟，测试不依赖实际运行时段。"""

        @classmethod
        def now(cls, tz=None):
            """返回已确认交易日的盘后时刻。"""
            value = datetime(2026, 12, 1, 8, tzinfo=UTC)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(breadth, "datetime", FixedDatetime)
    today = "2026-12-01"
    if mode in {"ok", "nonstat"}:
        result = breadth.collect_snapshot(settings, today)
        assert session.calls == [0, 160]
        view = market_breadth(settings, today)
        assert view["observed"] == 202
        assert view["counts"] == dict(up=101, down=100, flat=0, suspended=1, unknown=0)
        assert market_breadth(settings, today, include_beijing=False)["observed"] == 201
        assert (
            breadth.collect_snapshot(settings, today)["revision"] == result["revision"]
        )
        assert session.calls == [0, 160]
        manifest = read_json(
            Path(feed_version(DataIndex(settings), breadth.FEED_ID)["path"])
            / "manifest.json"
        )
        first, last, audit = manifest["source_refs"]
        for page in (first, last):
            assert (
                sha256_file(settings.storage_root / page["raw_path"]) == page["sha256"]
            )
        audit_path = settings.storage_root / audit["evidence_path"]
        assert sha256_file(audit_path) == audit["sha256"]
        assert audit["audit_fields"] == ["code", "stock_type", "state", "zxj", "zd"]
        changes = read_json(audit_path)["non_statistical_changes"]
        assert (
            len(changes) == audit["non_statistical_changes"] == int(mode == "nonstat")
        )
        if changes:
            assert changes[0] == {
                "code": "bj920001",
                "offset": 160,
                "fields": ["speed"],
                "conflicting_fields": [],
                "before": {"speed": "1.05"},
                "after": {"speed": "0.42"},
            }
    else:
        with pytest.raises((ValueError, PermissionError)) as error:
            breadth.collect_snapshot(settings, today)
        assert market_breadth(settings, today) is None
        assert len(session.calls) == (1 if mode == "retire" else 2)
        if mode in {"stock_type", "state", "zxj", "zd"}:
            assert "TENCENT_DUPLICATE_CONFLICT" in str(error.value)
            runs = settings.storage_root / "data_ops/runs"
            conflict = read_json(next(runs.glob("snapshot-*/conflict.json")))
            assert conflict["conflicting_fields"] == [mode]
            assert set(conflict["fields"]) == {"speed", mode}
        elif mode not in {"retire", "suspend_last"}:
            assert {
                "code": "TENCENT_MOVING_PAGES",
                "moving": "TENCENT_MOVING_PAGES",
                "missing": "TENCENT_MISSING_PAGE",
                "absent": "TENCENT_MISSING_FIELD",
                "scope": "TENCENT_SCOPE_MISMATCH",
            }[mode] in str(error.value)


def test_snapshot_query_separates_days_and_batches(tmp_path, monkeypatch):
    """跨日成员变化及同日再次发布后，每次只统计一个完整观察批次。"""
    from qrs.data.assets.feed_merge import merge_feed
    from qrs.data.assets.feeds import get_feed
    from qrs.io import write_json

    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    session = Session("ok", settings)
    monkeypatch.setattr(breadth, "build_http_session", lambda *args: session)
    observed_at = datetime(2026, 12, 1, 8, tzinfo=UTC)

    class FixedDatetime(datetime):
        """按测试步骤切换两天的盘后时刻。"""

        @classmethod
        def now(cls, tz=None):
            """返回当前合成采集时刻。"""
            return (
                observed_at.astimezone(tz) if tz else observed_at.replace(tzinfo=None)
            )

    monkeypatch.setattr(breadth, "datetime", FixedDatetime)
    breadth.collect_snapshot(settings, "2026-12-01")
    first = market_breadth(settings, "2026-12-01")
    assert first["observed"] == 202
    observed_at = datetime(2026, 12, 2, 8, tzinfo=UTC)
    session.records.pop()
    second = breadth.collect_snapshot(settings, "2026-12-02")
    assert market_breadth(settings, "2026-12-02")["observed"] == 201
    assert market_breadth(settings, "2026-12-01")["counts"] == first["counts"]
    assert market_breadth(settings, "2026-11-30") is None

    later = observed_at + pd.Timedelta(minutes=30)
    session.records[1]["zd"] = "-1"
    frame = breadth.normalize_snapshot(session.records, later, later)
    witness = dict(
        session_date="2026-12-02",
        collection_started_at=later.isoformat(),
        collection_finished_at=later.isoformat(),
        audit_fields=list(breadth.AUDIT_FIELDS),
        unique_records=len(frame),
    )
    path = settings.storage_root / "synthetic-later-audit.json"
    write_json(path, witness)
    newest = merge_feed(
        settings,
        breadth.FEED_ID,
        frame,
        get_feed(breadth.FEED_ID, settings).contract(),
        source_refs=[
            dict(**witness, evidence_path=path.name, sha256=sha256_file(path))
        ],
    )
    view = market_breadth(settings, "2026-12-02")
    assert view["observed"] == 201 and sum(view["counts"].values()) == 201
    assert view["counts"]["down"] == 101 and view["counts"]["up"] == 99
    assert view["reference"].endswith(newest["revision"])
    assert (
        market_breadth(settings, "2026-12-02", revision=second["revision"])["counts"][
            "up"
        ]
        == 100
    )
    assert market_breadth(settings, "2026-12-01")["counts"] == first["counts"]
    assert breadth.collect_snapshot(settings, "2026-12-02")["requests"] == 0
    assert session.calls == [0, 160, 0, 160]


def test_cold_snapshot_query_leaves_files_unchanged(tmp_path):
    """空池看盘查询不创建索引、运维库或缓存。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    before = set(tmp_path.rglob("*"))
    assert market_breadth(settings, "2026-12-01") is None
    assert set(tmp_path.rglob("*")) == before


def test_full_snapshot_rejects_limited_symbol_grant_before_network(
    tmp_path, monkeypatch
):
    """只获单票权限时，整市场分页在第一次请求前拒绝。"""
    from qrs.io import write_yaml

    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    write_yaml(
        settings.config_root / "data/access.yaml",
        dict(feeds={breadth.FEED_ID: dict(symbols=["sh600000"])}),
    )
    session = Session("ok", settings)
    monkeypatch.setattr(breadth, "build_http_session", lambda *args: session)

    class FixedDatetime(datetime):
        """固定已收盘交易日，使拒绝只由权限引起。"""

        @classmethod
        def now(cls, tz=None):
            """返回盘后时间。"""
            return datetime(2026, 12, 1, 8, tzinfo=UTC)

    monkeypatch.setattr(breadth, "datetime", FixedDatetime)
    with pytest.raises(PermissionError, match="限定标的授权"):
        breadth.collect_snapshot(settings, "2026-12-01")
    assert session.calls == []


@pytest.mark.parametrize("damage", [None, "missing_page", "raw_digest"])
def test_replay_keeps_original_clock_and_failure(tmp_path, monkeypatch, damage):
    """复审完整原件零出网，旧失败保持原样；缺页和损坏均阻止发布。"""
    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.sources.cn.tencent.replay import replay_snapshot
    from qrs.io import write_json

    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    session = Session("nonstat", settings)
    monkeypatch.setattr(breadth, "build_http_session", lambda *args: session)

    class FixedDatetime(datetime):
        """固定原始采集区间，复审不能把它改成复审时刻。"""

        @classmethod
        def now(cls, tz=None):
            """返回样本交易日盘后时刻。"""
            value = datetime(2026, 12, 1, 8, tzinfo=UTC)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(breadth, "datetime", FixedDatetime)

    def old_normalizer(*args):
        """模拟修复前的类型解析错误，原件已经取齐。"""
        raise ValueError("旧类型解析失败")

    monkeypatch.setattr(breadth, "normalize_snapshot", old_normalizer)
    with pytest.raises(ValueError, match="旧类型"):
        breadth.collect_snapshot(settings, "2026-12-01")
    source_path = next(
        (settings.storage_root / "data_ops/runs").glob("snapshot-*/pages.json")
    )
    checkpoint = read_json(source_path)
    assert len(checkpoint["pages"]) == 2
    if damage == "missing_page":
        checkpoint["pages"].pop()
        write_json(source_path, checkpoint)
    elif damage == "raw_digest":
        raw = settings.storage_root / checkpoint["pages"][0]["raw_path"]
        raw.write_bytes(raw.read_bytes() + b" ")
    digest = sha256_file(source_path)
    if damage is not None:
        with pytest.raises(ValueError):
            replay_snapshot(settings, source_path.parent.name)
        assert market_breadth(settings, "2026-12-01") is None
    else:
        result = replay_snapshot(settings, source_path.parent.name)
        assert result["requests"] == result["bytes"] == 0
        assert result["non_statistical_changes"] == 1
        assert result["observed"] == 202
        row = feed_version(DataIndex(settings), breadth.FEED_ID)
        manifest = read_json(Path(row["path"]) / "manifest.json")
        frame = read_feed_frame(
            DataIndex(settings),
            breadth.FEED_ID,
            row["revision"],
            symbols=manifest["symbols"],
            start="2026-12-01",
            end_exclusive="2026-12-02",
        )
        assert frame.available_at.eq(pd.Timestamp("2026-12-01T08:00:00Z")).all()
        assert frame.collection_started_at.eq(
            pd.Timestamp("2026-12-01T08:00:00Z")
        ).all()
        assert market_breadth(settings, "2026-12-01")["counts"]["up"] == 101
    assert sha256_file(source_path) == digest
    assert session.calls == [0, 160]
