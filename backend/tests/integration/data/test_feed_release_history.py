"""独立验证同键多次发布的资格、针对发布的时间纠错及无关历史读取成本。"""

import pandas as pd
import pytest
from support.feed_fixtures import FEED, publish, rows, settings_at

from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest


def released(value=1.0, hour=17):
    """业务日固定，纽约时间记录每次实际可用时刻。"""
    frame = rows(value=value)
    frame["available_at"] = pd.Timestamp(
        f"2026-12-01 {hour}:00", tz="America/New_York"
    ).tz_convert("UTC")
    return frame


def prices(settings, revision, hour, symbols=None, policy="reported_at"):
    """对同一冻结版本更换决策时刻，直接核对真正返回的值。"""
    return PITDataPanel(
        settings,
        PITPanelRequest(
            price_feed=FEED + "@" + revision,
            symbols=symbols or ["A"],
            start="2026-12-01",
            end_exclusive="2026-12-02",
            decision_at=pd.Timestamp(f"2026-12-01 {hour}:00", tz="America/New_York"),
            availability_policy=policy,
        ),
    ).prices


def test_latest_visible_value_uses_its_own_qualification(tmp_path):
    """不合格的新值拒绝研究，不能继承旧资格或退回旧值。"""
    s = settings_at(tmp_path)
    first = publish(s, released())
    second = publish(
        s, released(2, 19), eligibility="exploration", accept_historical_revision=True
    )
    assert prices(s, second["revision"], 18).close.tolist() == [1.0]
    with pytest.raises(ValueError, match="资格"):
        prices(s, second["revision"], 20)
    third = publish(s, rows("B"))
    assert prices(s, third["revision"], 20, ["B"]).close.tolist() == [1.0]
    assert prices(s, first["revision"], 20).close.tolist() == [1.0]


@pytest.mark.parametrize("policy", ["reported_at", "session_close"])
@pytest.mark.parametrize("second_release", [True, False])
def test_time_correction_preserves_other_publications(tmp_path, policy, second_release):
    """纠正第二次发布不会删掉第一次；单值纠时也必须保留已证明的时间屏障。"""
    s = settings_at(tmp_path)
    first = publish(s, released())
    target = (
        publish(s, released(2, 19), accept_historical_revision=True)
        if second_release
        else first
    )
    value = 2 if second_release else 1
    fixed = publish(
        s,
        released(value, 20),
        accept_historical_revision=True,
        availability_correction="合成上游公告固定这次发布的真实时刻",
        availability_correction_revision=target["revision"],
    )
    assert [
        prices(s, fixed["revision"], hour, policy=policy).close.tolist()
        for hour in (18, 19, 20)
    ] == ([[1.0], [1.0], [2.0]] if second_release else [[], [], [1.0]])
    assert prices(s, first["revision"], 18).close.tolist() == [1.0]


@pytest.mark.parametrize("hour", [16, 17])
def test_normal_revision_rejects_reversed_or_same_clock(tmp_path, hour):
    """接受历史修订也不能把新值倒放或放进原发布的同一时刻。"""
    s = settings_at(tmp_path)
    publish(s, released())
    with pytest.raises(ValueError, match="NON_MONOTONIC"):
        publish(s, released(2, hour), accept_historical_revision=True)


def test_time_correction_cannot_reverse_two_existing_releases(tmp_path):
    """针对旧发布的纠时也须保持该键其余真实发布的先后顺序。"""
    s = settings_at(tmp_path)
    first = publish(s, released())
    publish(s, released(2, 19), accept_historical_revision=True)
    with pytest.raises(ValueError, match="NON_MONOTONIC"):
        publish(
            s,
            released(1, 20),
            accept_historical_revision=True,
            availability_correction="contradictory synthetic publication clocks",
            availability_correction_revision=first["revision"],
        )


def test_time_correction_permission_applies_only_to_changed_keys(tmp_path):
    """纠时依据撤权后拒绝更正的 A，原 B 与已有冻结 A 仍能独立读取。"""
    from integration.data.test_reference_access import native

    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.assets.index import DataIndex
    from qrs.io import write_yaml

    s = settings_at(tmp_path)
    first = publish(s, pd.concat([released(), rows("B")], ignore_index=True))
    native(s, "clock-proof")
    fixed = publish(
        s,
        released(1, 20),
        accept_historical_revision=True,
        availability_correction="synthetic clock document",
        availability_correction_revision=first["revision"],
        source_refs=[
            dict(source_id="derived", dataset_id="clock-proof", revision="r1")
        ],
    )
    write_yaml(
        s.config_root / "data/access.yaml",
        dict(feeds={"native:derived/clock-proof": dict(derive=False)}),
    )
    for revision, symbol, allowed in [
        (fixed["revision"], "A", False),
        (fixed["revision"], "B", True),
        (first["revision"], "A", True),
    ]:

        def read(revision=revision, symbol=symbol):
            """只消费正在验收的冻结版本和证券。"""
            return read_feed_frame(
                DataIndex(s),
                FEED,
                revision,
                symbols=[symbol],
                start="2026-12-01",
                end_exclusive="2026-12-02",
                require_research=True,
            )

        if allowed:
            assert read().close.tolist() == [1]
        else:
            with pytest.raises(PermissionError, match="derive"):
                read()


def test_replaced_clock_evidence_does_not_remain_a_current_dependency(tmp_path):
    """第二份依据取代错误时刻后，撤销第一份依据只影响原冻结版本。"""
    from integration.data.test_reference_access import native

    from qrs.io import write_yaml

    s = settings_at(tmp_path)
    first = publish(s, released())
    versions = []
    for name, hour in [("clock-old", 20), ("clock-new", 19)]:
        native(s, name)
        versions.append(
            publish(
                s,
                released(1, hour),
                accept_historical_revision=True,
                availability_correction="synthetic corrected source clock",
                availability_correction_revision=first["revision"],
                source_refs=[dict(source_id="derived", dataset_id=name, revision="r1")],
            )
        )
    write_yaml(
        s.config_root / "data/access.yaml",
        dict(feeds={"native:derived/clock-old": dict(derive=False)}),
    )
    assert prices(s, versions[1]["revision"], 20).close.tolist() == [1]
    with pytest.raises(PermissionError):
        prices(s, versions[0]["revision"], 20)


@pytest.mark.parametrize("versions", [1, 24, 240])
def test_unrelated_appends_decode_only_requested_partition(
    tmp_path, monkeypatch, versions
):
    """其他证券多次追加，不增加一只证券一天的分区解码次数。"""
    from qrs.data.assets import feed_read

    s = settings_at(tmp_path)
    for number in range(versions):
        result = publish(s, rows("X" + str(number)))
    calls = []
    original = feed_read.read_partition

    def decoded(*args, **kwargs):
        """保留真实读取，记录每次解码实际返回的行数。"""
        frame = original(*args, **kwargs)
        calls.append(len(frame))
        return frame

    monkeypatch.setattr(feed_read, "read_partition", decoded)
    assert prices(s, result["revision"], 20, ["X0"]).close.tolist() == [1.0]
    assert calls == [1]


def test_history_compare_reads_only_local_symbols(tmp_path, monkeypatch):
    """每块只向 Parquet 传递相交证券，修订一行后核实其他证券及旧版本。"""
    from qrs.data.assets import feed_batches

    s = settings_at(tmp_path)
    names = list("ABCDEFGH")
    first = publish(s, pd.concat([rows(k) for k in names], ignore_index=True))
    reads = []
    original = feed_batches.partition_frame

    def capture(root, entry, **kwargs):
        """记录合并读取范围，保留原来的摘要与权限检查。"""
        selected = kwargs.get("symbols")
        if selected is not None:
            reads.append((set(selected), set(entry["symbols"])))
        return original(root, entry, **kwargs)

    monkeypatch.setattr(feed_batches, "partition_frame", capture)
    changed = pd.concat(
        [rows(k, value=2.0 if k == "C" else 1.0, hour=23) for k in names],
        ignore_index=True,
    )
    result = publish(s, changed, accept_historical_revision=True)
    assert result["changed_rows"] == 1
    assert result["overlap_rows"] == 8
    assert result["added_rows"] == 0
    assert reads and all(scope <= actual for scope, actual in reads)
    assert prices(s, first["revision"], 20, names).close.sum() == 8
    assert prices(s, result["revision"], 20, names).close.sum() == 9
