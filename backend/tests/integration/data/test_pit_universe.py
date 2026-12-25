"""验证历史成员与退市损失，防止把当前成分回填为历史成分。"""

import pandas as pd
import pytest

from qrs.data.universe.pit import (
    build_pit_universe_from_table,
    delisting_events,
    load_universe,
    members_as_of,
    membership_mask,
)


def test_delisted_member_is_present_before_and_removed_at_event(demo_settings):
    """退市之前仍是成员，退市当天起移出，补偿收益精确保留负 35%。"""
    settings, metadata = demo_settings
    universe = load_universe(settings, *metadata["universe"].split("@"))
    event = metadata["delisted_at"]
    prior = (pd.Timestamp(event) - pd.Timedelta(days=1)).date().isoformat()
    symbol = metadata["delisted_symbol"]
    assert symbol in members_as_of(universe, prior)
    assert symbol not in members_as_of(universe, event)
    mask = membership_mask(universe, [prior, event], [symbol])
    assert mask[symbol].tolist() == [True, False]
    events = delisting_events(
        universe, prior, (pd.Timestamp(event) + pd.Timedelta(days=1)).date().isoformat()
    )
    assert events.symbol.tolist() == [symbol] and events.delisting_return.tolist() == [
        -0.35
    ]


def test_unknown_delisting_return_stays_unknown_and_overlap_fails(demo_settings):
    """缺少退市收益不能填零；同一证券重叠区间不能通过审计。"""
    settings, metadata = demo_settings
    universe = load_universe(settings, *metadata["universe"].split("@"))
    frame = universe.members.copy()
    frame["delisting_return"] = float("nan")
    _, manifest = build_pit_universe_from_table(
        settings, "unknown-delist-return", frame
    )
    unknown = load_universe(settings, "unknown-delist-return", manifest["revision"])
    assert (
        delisting_events(unknown, "2023-01-01", "2026-01-01")
        .delisting_return.isna()
        .all()
    )
    frame = pd.concat([frame, frame.iloc[:1]], ignore_index=True)
    with pytest.raises(ValueError, match="重叠"):
        build_pit_universe_from_table(settings, "bad-overlap", frame)


def test_late_membership_uses_available_at_and_nanosecond_identity(tmp_path):
    """一月生效三月才可知，二月不能查询；单纳秒变化形成不同版本。"""
    from qrs.config import Settings

    settings = Settings(tmp_path, tmp_path / "storage")
    row = dict(
        symbol="REAL",
        entity_id="issuer-1",
        effective_from="2024-01-02",
        effective_to=None,
        status="active",
        delisted_at=None,
        delisting_return=None,
        source_revision="input-v1",
        available_at="2024-03-01T12:00:00.000000001Z",
    )
    _, manifest = build_pit_universe_from_table(
        settings, "late-members", pd.DataFrame([row])
    )
    universe = load_universe(settings, "late-members", manifest["revision"])
    assert manifest["availability_mode"] == "recorded"
    assert members_as_of(universe, "2024-02-01") == []
    assert (
        members_as_of(universe, "2024-03-01", decision_at="2024-03-01T12:00:00Z") == []
    )
    assert members_as_of(universe, "2024-03-01", decision_at=row["available_at"]) == [
        "REAL"
    ]
    assert universe.members.available_at.iloc[0] == pd.Timestamp(row["available_at"])
    mask = membership_mask(
        universe,
        ["2024-02-01", "2024-03-01"],
        ["REAL"],
        decision_at={
            "2024-02-01": pd.Timestamp("2024-02-01T22:00Z"),
            "2024-03-01": pd.Timestamp("2024-03-01T22:00Z"),
        },
    )
    assert mask.REAL.tolist() == [False, True]
    _, later = build_pit_universe_from_table(
        settings,
        "late-members",
        pd.DataFrame([{**row, "available_at": "2024-03-01T12:00:00.000000002Z"}]),
    )
    assert later["revision"] != manifest["revision"]
    with pytest.raises(ValueError, match="时区"):
        members_as_of(universe, "2024-03-01", decision_at="2024-03-01T12:00:00")
    with pytest.raises(ValueError, match="完整覆盖"):
        membership_mask(universe, ["2024-03-01"], decision_at={})


@pytest.mark.parametrize("invalid", [None, "not-a-date", "2024-03-01T12:00:00"])
def test_explicit_member_availability_must_be_valid(tmp_path, invalid):
    """提供可知列后缺失或无时区时间直接失败，日期字符串可以明确按 UTC 保存。"""
    from qrs.config import Settings

    frame = pd.DataFrame(
        [
            dict(
                symbol="REAL",
                entity_id="issuer-1",
                effective_from="2024-01-02",
                effective_to=None,
                status="active",
                delisted_at=None,
                delisting_return=None,
                source_revision="input-v1",
                available_at=invalid,
            )
        ]
    )
    with pytest.raises((ValueError, TypeError)):
        build_pit_universe_from_table(
            Settings(tmp_path, tmp_path / "storage"), "invalid-clock", frame
        )


def test_legacy_member_availability_assumption_is_explicit(demo_settings):
    """缺少可知列时标注生效日假设，原始表不补造 available_at。"""
    settings, metadata = demo_settings
    universe = load_universe(settings, *metadata["universe"].split("@"))
    assert universe.manifest["availability_mode"] == "effective_date_assumed"
    assert "available_at" not in universe.members


def test_legacy_pit_revision_keeps_original_hash(tmp_path):
    """新读取器仍按旧摘要算法核验 1.0 工件，避免强制迁移原件。"""
    import hashlib
    import json

    from qrs.config import Settings
    from qrs.io import sha256_file, write_json

    settings = Settings(tmp_path, tmp_path / "storage")
    frame = pd.DataFrame(
        [
            dict(
                symbol="OLD",
                entity_id="issuer-old",
                effective_from="2024-01-02",
                effective_to=None,
                status="active",
                delisted_at=None,
                delisting_return=float("nan"),
                source_revision="original",
            )
        ]
    )
    payload = dict(
        members=json.loads(frame.to_json(orient="records")),
        source_refs=[],
        membership_mode="point_in_time_intervals",
    )
    revision = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    root = settings.universes_root / "original" / "revisions" / revision
    root.mkdir(parents=True)
    frame.to_parquet(root / "members.parquet", index=False)
    (root / "symbols.txt").write_text("OLD\n")
    write_json(
        root / "manifest.json",
        dict(
            schema_version="universe-pit-1.0",
            universe_id="original",
            revision=revision,
            membership_mode="point_in_time_intervals",
            source_refs=[],
            members_sha256=sha256_file(root / "members.parquet"),
            symbols_sha256=sha256_file(root / "symbols.txt"),
        ),
    )
    original = sha256_file(root / "manifest.json")
    loaded = load_universe(settings, "original", revision)
    assert loaded.manifest["availability_mode"] == "effective_date_assumed"
    assert members_as_of(loaded, "2024-02-01") == ["OLD"]
    assert sha256_file(root / "manifest.json") == original


def test_security_master_declares_revision_limit_and_true_discovery_time(
    tmp_path, monkeypatch
):
    """供应商日期状态不能冒充旧修订原件，可知时间沿用上游记录。"""
    from types import SimpleNamespace

    from qrs.config import Settings
    from qrs.data.assets import feed_index, feed_read, index
    from qrs.data.universe.pit import build_pit_universe_from_security_master
    from qrs.io import write_json

    settings = Settings(tmp_path, tmp_path / "storage")
    source = tmp_path / "source"
    write_json(source / "manifest.json", {"symbols": ["REAL"]})
    frame = pd.DataFrame(
        [
            dict(
                symbol="REAL",
                cik="0000000001",
                timestamp=pd.Timestamp("2024-01-02T05:00Z"),
                available_at=pd.Timestamp("2024-03-01T12:00Z"),
                active=True,
            )
        ]
    )
    monkeypatch.setattr(
        index, "DataIndex", lambda _: SimpleNamespace(settings=settings)
    )
    monkeypatch.setattr(
        feed_index,
        "feed_version",
        lambda *_: dict(
            path=str(source), start="2024-01-02", end_exclusive="2024-01-03"
        ),
    )
    monkeypatch.setattr(feed_read, "read_feed_frame", lambda *_, **__: frame)
    _, manifest = build_pit_universe_from_security_master(settings, "source-v1")
    universe = load_universe(settings, "us-security-history", manifest["revision"])
    assert "revision_vintage_not_exposed" in manifest["vendor_revision_limit"]
    assert (
        manifest["revision_provenance"]["historical_revision_reconstruction"] is False
    )
    assert members_as_of(universe, "2024-02-01") == []
    assert members_as_of(universe, "2024-03-04") == ["REAL"]
    assert universe.members.delisting_return.isna().all()


def test_suspension_and_reuse_preserve_comparison_scope(tmp_path):
    """停牌仍在比较全集，退出日后复用同码须有独立主体。"""
    from qrs.config import Settings

    settings = Settings(tmp_path, tmp_path / "storage")
    rows = []
    for start, end, status, entity in [
        ("2026-12-18", "2026-12-21", "active", "A"),
        ("2026-12-21", "2026-12-22", "suspended", "A"),
        ("2026-12-22", "2026-12-23", "delisted", "A"),
        ("2026-12-24", None, "active", "B"),
    ]:
        rows.append(
            dict(
                symbol="600001.SSE",
                entity_id=entity,
                effective_from=start,
                effective_to=end,
                status=status,
                delisted_at=end if status == "delisted" else None,
                delisting_return=None,
                source_revision="synthetic",
                available_at=start + "T01:00Z",
            )
        )
    frame = pd.DataFrame(rows)
    _, manifest = build_pit_universe_from_table(settings, "cn", frame)
    universe = load_universe(settings, "cn", manifest["revision"])
    dates = [f"2026-12-{v}" for v in [18, 21, 22, 23, 24]]
    assert membership_mask(universe, dates).iloc[:, 0].tolist() == [
        True,
        False,
        True,
        False,
        True,
    ]
    assert membership_mask(universe, dates, include_suspended=True).iloc[
        :, 0
    ].tolist() == [True, True, True, False, True]
    with pytest.raises(ValueError, match="缺少明确退市日"):
        build_pit_universe_from_table(settings, "bad", frame.assign(delisted_at=None))
