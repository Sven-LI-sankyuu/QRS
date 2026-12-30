"""结算后换版只承接已核清的原账和后续时段。用独立摘要链检验每个断点。"""

from datetime import UTC, datetime, timedelta

import pytest

from qrs.deployment.controls import protected_handoff
from qrs.deployment.controls.strategy_handoff import digest
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.storage.event_journal import EventJournal

DAY = "2026-12-29"
NEXT = "2026-12-30"
OPEN = datetime(2026, 12, 29, 14, 30, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=390)


def stopped_day(directory, fault):
    """构造一次正常收盘和停机，每次仅破坏一个事实。"""
    source = EventJournal(
        JournalIdentity(
            deployment_id="paper-case",
            release_id="old",
            strategy_id="sample",
            created_at=OPEN,
        ),
        directory,
    )
    terms = dict(
        session=DAY,
        revision=dict(digest="bundle"),
        release_id="old",
        opened=OPEN.isoformat(),
        closed=CLOSE.isoformat(),
    )
    auth = source.append("session_authorization", dict(terms=terms), "session:" + DAY)
    source.append("deployment_contract", dict(runtime_identity="prior"))
    source.append("observation_started", dict(event_id="poll"))
    source.append(
        "observation_complete",
        dict(event_id="other" if fault == "observation" else "poll"),
    )
    source.append(
        "market_health",
        dict(
            session_open=OPEN.isoformat(),
            session_close=CLOSE.isoformat(),
            conditions=[],
        ),
    )
    source.append(
        "market_input_state",
        dict(
            session=DAY,
            state=dict(
                input=dict(
                    revision="bundle",
                    close_emitted=False,
                    through=(CLOSE - timedelta(minutes=1)).isoformat(),
                ),
                bars=[],
                late=[],
            ),
        ),
    )
    at = CLOSE + timedelta(seconds=3)
    event = dict(
        event_id="close",
        decision=dict(
            signal_at=(
                CLOSE - timedelta(minutes=int(fault == "other_time"))
            ).isoformat(),
            input_version="wrong" if fault == "wrong_input" else "bundle",
            features=dict(event_kind="close"),
        ),
    )
    receipt = source.append(
        "session_receipt",
        dict(
            session=DAY,
            event=event,
            received_at=at.isoformat(),
            inputs={"day": "proof"},
        ),
        "settlement-input:" + DAY,
    )
    status = dict(
        session=DAY,
        authorization=auth.digest,
        at=at.isoformat(),
        fills=["fill"],
        protection=[dict(symbol="A", owned="2", covered="2", confirmed=fault != "gap")],
    )
    if fault != "missing_ledger":
        source.append(
            "session_reconciled",
            dict(status, authorization="other") if fault == "ledger" else status,
            "ledger:" + DAY,
        )
    source.append("deployment_input", event, "input:close")
    source.append(
        "strategy_input",
        dict(
            input_version="bundle",
            features=dict(event_kind="close", session_inputs={"day": "proof"}),
        ),
        "context:close",
    )
    if fault != "pending":
        source.append(
            "deployment_complete",
            dict(event_id="close", settlement=DAY),
            "complete:close",
        )
    if fault != "missing_close":
        closed = source.append(
            "session_closed",
            dict(
                status,
                result=dict(settled=True),
                received_at=at.isoformat(),
                source_at=event["decision"]["signal_at"],
                receipt="different" if fault == "receipt" else receipt.digest,
            ),
            "settled:" + DAY,
        )
    if fault == "trading":
        source.append("vnpy_submission", dict(symbol="A"))
    if fault == "other_grant":
        source.append(
            "session_authorization",
            dict(terms=dict(terms, session=NEXT)),
            "session:" + NEXT,
        )
    if fault == "active":
        source.append("protection_state", dict(active={"A": {"missing": 2}}))
    source.append(
        "vnpy_checkpoint",
        dict(
            release="old",
            runtime_identity="prior",
            tickets={},
            instructions=dict(intents={}, done={}, retired=[]),
            input_reference=None,
            unreported=["order"] if fault == "unreported" else [],
            fills=["fill", "late"] if fault == "late_fill" else ["fill"],
            fill_progress={} if fault == "progress" else dict(fill=2),
        ),
    )
    last = source.append(
        "vnpy_shutdown", dict(state="pending" if fault == "shutdown" else "verified")
    )
    if fault == "later":
        last = source.append("another_event", {})
    review = dict(
        cycle_grant="wrong" if fault == "grant" else digest(auth.payload),
        revision="wrong" if fault == "revision" else "bundle",
        closed_session=DAY,
        settlement="wrong" if fault in ("missing_close", "digest") else closed.digest,
    )
    return source, last.digest, review


@pytest.mark.parametrize(
    "fault",
    [
        "valid",
        "pending",
        "other_time",
        "wrong_input",
        "ledger",
        "missing_ledger",
        "missing_close",
        "receipt",
        "grant",
        "revision",
        "digest",
        "unreported",
        "gap",
        "active",
        "progress",
        "trading",
        "before",
        "other_grant",
        "shutdown",
        "later",
        "late_fill",
        "observation",
        "pending_id",
    ],
)
def test_checked_settlement(tmp_path, fault):
    """盘前只认原日志中的授权、原始收盘、核账、回调和最终停机。"""
    source, tip, review = stopped_day(tmp_path / "old", fault)
    now = OPEN if fault == "before" else CLOSE + timedelta(hours=3)
    args = source, tip, "quotes:test" if fault == "pending_id" else None, now
    if fault == "valid":
        cp, context, _ = protected_handoff.reviewed_checkpoint(
            *args, inline_review=review
        )
        assert cp.payload["fills"] == ["fill"]
        assert [item.event_id for item in context] == ["context:close"]
    else:
        with pytest.raises(ValueError):
            protected_handoff.reviewed_checkpoint(*args, inline_review=review)
