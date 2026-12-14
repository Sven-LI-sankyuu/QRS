"""验证真实提交时钟、来源幂等和截止条件不可变。"""

from datetime import UTC, datetime, timedelta

import pytest

from qrs.deployment.releases import input_revisions as revisions


def test_source_retry_preserves_commit(tmp_path):
    """普通版本不得升级，截止与内容须逐项一致，丢失凭证不能重签。"""
    now = datetime.now(UTC)
    deadline = now + timedelta(hours=1)
    sample = tmp_path / "data"
    sample.write_text("one")
    args = dict(
        strategy_id="fixture", symbols=["A"], available_at=now, inputs={"a": sample}
    )
    directory = tmp_path / "input"
    publish = revisions.publish_input_revision
    publish(directory, source_revision="ordinary", **args)
    with pytest.raises(ValueError, match="截止"):
        publish(directory, source_revision="ordinary", publish_before=deadline, **args)
    args.update(source_revision="timed", publish_before=deadline)
    row = publish(directory, **args)
    assert publish(directory, **args) == row
    assert (
        revisions.require_session_input(
            directory, row.digest, "fixture", deadline, datetime.now(UTC)
        )
        == row
    )
    for change in (
        dict(publish_before=None),
        dict(publish_before=deadline + timedelta(seconds=1)),
        dict(strategy_id="other"),
        dict(symbols=["B"]),
        dict(available_at=now - timedelta(seconds=1)),
    ):
        with pytest.raises(ValueError):
            publish(directory, **(args | change))
    with pytest.raises(ValueError):
        revisions.require_session_input(
            directory,
            row.digest,
            "fixture",
            deadline + timedelta(days=1),
            datetime.now(UTC),
        )
    revisions._revision_receipt(directory, row.digest).unlink()
    with pytest.raises(ValueError, match="凭证"):
        revisions.require_session_input(
            directory, row.digest, "fixture", deadline, datetime.now(UTC)
        )
    with pytest.raises(ValueError, match="重签"):
        publish(directory, **args)


def test_archive_crosses_deadline(tmp_path, monkeypatch):
    """归档前尚有时间，结束时恰到截止也必须拒绝。"""
    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=1)
    sample = tmp_path / "material"
    sample.write_text("data")
    original = revisions._archive_file

    class Clock(datetime):
        """以确定时钟模拟慢磁盘。"""

        @classmethod
        def now(cls, tz):
            """归档结束时已到截止。"""
            return deadline

    def slow(*args):
        """先落盘再切换时钟。"""
        result = original(*args)
        monkeypatch.setattr(revisions, "datetime", Clock)
        return result

    monkeypatch.setattr(revisions, "_archive_file", slow)
    with pytest.raises(ValueError, match="截止"):
        revisions.publish_input_revision(
            tmp_path / "versions",
            strategy_id="fixture",
            source_revision="a",
            symbols=["A"],
            inputs={"a": sample},
            available_at=now,
            publish_before=deadline,
        )
    assert not revisions.read_input_revisions(tmp_path / "versions")
