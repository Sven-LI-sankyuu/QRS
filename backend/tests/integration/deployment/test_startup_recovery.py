"""覆盖周期已接管、发送端连接失败、首个决策前退出的严格恢复范围。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Row

import pytest

from qrs.deployment.controls import startup_recovery as recovery


def chain():
    """已核销的一次启动与随后的管家故障。"""
    at = datetime(2026, 1, 6, 14, 30, 20, tzinfo=UTC)
    permit = dict(
        binding=dict(sequence=1), operator="alice", activated_at=at.isoformat()
    )
    return permit, [
        (at - timedelta(seconds=1), Row(state="armed", operator="alice"), "a"),
        (
            at + timedelta(seconds=1),
            Row(
                state="halted",
                operator="managed_gateway",
                trigger_source="manual",
                reason="gateway_managed_restart_requires_explicit_resume",
            ),
            "b",
        ),
    ]


def test_only_confirmed_manager_stop():
    """只有唯一且紧随启动的系统停单可被显式复核。"""
    permit, events = chain()
    recovery.check_stop(events, permit, 2)
    for later in (events[:-1], events + events[-1:]):
        with pytest.raises(ValueError):
            recovery.check_stop(later, permit, len(later))


@pytest.mark.parametrize(
    "key,value",
    [
        ("operator", "alice"),
        ("trigger_source", "risk"),
        ("state", "armed"),
        ("reason", "operator_stop"),
        ("reason", "hard_limit"),
    ],
)
def test_any_later_veto_wins(key, value):
    """同样的手动来源不代表停单者和理由相同。"""
    permit, events = chain()
    setattr(events[-1][1], key, value)
    with pytest.raises(ValueError):
        recovery.check_stop(events, permit, 2)
