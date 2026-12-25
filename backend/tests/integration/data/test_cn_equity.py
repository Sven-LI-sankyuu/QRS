"""用合成登记日股数和独立价格预期核对分红到账和可知时间。"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from qrs.data.instruments.cn_equity import Distribution, distribution_at


def test_distribution_restatement_is_not_paid_twice():
    """100 股送转后 180 股，现金从应收到可用，更正只改变此后版本。"""
    times = [datetime(2026, 12, day, 1, tzinfo=UTC) for day in (18, 21, 22, 23, 24, 25)]
    event = Distribution(
        event_id="A",
        revision="v1",
        available_at=times[0],
        ex_at=times[1],
        shares_at=times[2],
        cash_at=times[3],
        cash_per_share="2.52",
        share_ratio="1.8",
    )
    amended = event.model_copy(
        update=dict(revision="v2", available_at=times[4], cash_per_share=Decimal("2.5"))
    )
    frozen = [distribution_at([event], at, 100) for at in times]
    result = [distribution_at([event, amended], at, 100) for at in times]
    assert result[:4] == frozen[:4]
    assert [
        tuple(v[k] for k in ("shares", "pending_shares", "receivable", "cash"))
        for v in result
    ] == [
        (100, 0, 0, 0),
        (100, 80, 252, 0),
        (180, 0, 252, 0),
        (180, 0, 0, 252),
        (180, 0, 0, 250),
        (180, 0, 0, 250),
    ]
    assert frozen[-1]["cash"] == 252
    late = event.model_copy(update=dict(available_at=times[2]))
    assert distribution_at([late], times[1], 100) == frozen[0]
    assert distribution_at([late], times[2], 100) == frozen[2]
    with pytest.raises(ValueError, match="零碎股"):
        distribution_at([event], times[3], 1)


def test_session_uses_next_open_and_known_terms_only():
    """周五收盘只能在周一已知交易约束的开盘时刻核对意图。"""
    from datetime import date

    from qrs.data.instruments.cn_equity import SessionTerms

    opening = datetime(2026, 12, 21, 1, 30, tzinfo=UTC)
    terms = SessionTerms(
        symbol="SYN.SSE",
        board="合成",
        session=opening.date(),
        available_at=opening,
        revision="sample",
        suspended=False,
        lower=9,
        upper=11,
        lot=100,
        tick="0.01",
        sellable=0,
        buy_fee_rate="0.0005",
        sell_fee_rate="0.0005",
    )
    terms.check_clock(date(2026, 12, 18), opening)
    with pytest.raises(ValueError, match="错位"):
        terms.check_clock(date(2026, 12, 17), opening)
    with pytest.raises(ValueError, match="尚未知"):
        terms.check_clock(date(2026, 12, 18), opening.replace(minute=29))
    with pytest.raises(ValueError, match="报价精度"):
        SessionTerms.model_validate(dict(terms.model_dump(), lower="9.005"))
