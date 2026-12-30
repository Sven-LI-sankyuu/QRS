"""通过真实日志确认同日中断的最小交接范围，以及合同或资金授权变化后的拒绝。"""

from datetime import UTC, datetime

import pytest

from qrs.deployment.controls.cycle_repair import check_interruption
from qrs.deployment.controls.strategy_handoff import digest
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.storage.event_journal import EventJournal


@pytest.mark.parametrize(
    "case",
    [
        "verified",
        "two_inputs",
        "context",
        "minute",
        "different_package",
        "different_grant",
        "not_acknowledged",
        "stale_snapshot",
        "different_client",
        "different_ticket",
        "pending_callback",
        "unmapped_fill",
        "new_action",
        "new_submission",
        "new_execution",
        "missing_protection",
        "pending_cancel",
        "store_only",
        "not_halted",
    ],
)
def test_only_interrupted_quote_with_settled_cancellation(tmp_path, case):
    """只接续尚未送达的单次报价，不能跳过新动作、部分凭证或保护责任。"""
    source = EventJournal(
        JournalIdentity(
            deployment_id="example",
            release_id="old",
            strategy_id="sample",
            created_at=datetime.now(UTC),
        ),
        tmp_path,
    )
    item = "quotes:sample"
    pending = {item, "other"} if case == "two_inputs" else {item}
    grant = source.append(
        "session_authorization",
        dict(terms=dict(session="2026-01-06", revision=dict(digest="published"))),
        "session:2026-01-06",
    )
    source.append(
        "observation_complete",
        dict(
            acknowledged=case != "not_acknowledged",
            invalidation=case == "stale_snapshot",
        ),
    )
    kind = "minute" if case == "minute" else "quote"
    source.append(
        "deployment_input",
        dict(event_id=item, quotes=[], decision=dict(features=dict(event_kind=kind))),
        "input:" + item,
    )
    if case == "context":
        source.append("strategy_input", {}, "context:" + item)
    extra = {
        "new_action": "vnpy_action",
        "new_submission": "vnpy_submission",
        "new_execution": "execution_protection",
    }
    if case in extra:
        source.append(extra[case], {})
    if case == "missing_protection":
        source.append("protection_state", dict(active={"TEST": {"missing": 1}}))
    ticket = dict(
        order_id="2:3",
        state="open" if case == "pending_cancel" else "canceled",
        broker_status="local" if case == "store_only" else "Cancelled",
        request=dict(side="buy", condition={"symbol": "TEST"}, client_order_id="abc"),
    )
    source.append(
        "order_processing_result",
        dict(
            order_id="2:3",
            client_id="xyz" if case == "different_client" else "abc",
            receipt=dict(ticket, order_id="2:4")
            if case == "different_ticket"
            else ticket,
        ),
    )
    checkpoint = source.append(
        "vnpy_checkpoint",
        dict(
            tickets={"2:3": ticket},
            unreported=["2:3"] if case == "pending_callback" else [],
            fill_progress={},
            fills=["fill"] if case == "unmapped_fill" else [],
        ),
    )
    shutdown = source.append("vnpy_shutdown", dict(state="verified"))
    last = source.append(
        "shutdown_repair",
        dict(
            state="verified",
            authorization="armed" if case == "not_halted" else "halted",
            release="old",
        ),
    )
    review = dict(
        cycle_grant="another" if case == "different_grant" else digest(grant.payload),
        revision="another" if case == "different_package" else "published",
    )
    args = source, pending, item, review, last, checkpoint, shutdown
    if case == "verified":
        check_interruption(*args)
    else:
        with pytest.raises(ValueError, match="行情已交付|撤单、原日包"):
            check_interruption(*args)
