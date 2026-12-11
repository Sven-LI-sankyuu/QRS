"""独立验算外部资金流、时间加权收益以及缺少估值时的金额损益。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from qrs.brokers.accounts.returns import (
    AccountReturnPeriod,
    ExternalFlowValuation,
    account_return_path,
)


def test_statement_cache_rechecks_receipts_and_preserves_observation_time(
    tmp_path, monkeypatch
):
    """缓存命中仍核对原件与接收清单，返回列表可修改且接收时间变化及时生效。"""
    import hashlib
    import os
    from datetime import date
    from types import SimpleNamespace

    from qrs.brokers.adapters.ibkr.statements.models import (
        AccountActivity,
        ActivityPeriod,
        NetAsset,
    )
    from qrs.deployment.observation import statement_sources as sources
    from qrs.io import write_json

    raw = b"synthetic-account-report"
    digest = hashlib.sha256(raw).hexdigest()
    first, last = date(2026, 12, 9), date(2026, 12, 10)
    navs = tuple(
        NetAsset(
            day,
            Decimal(value),
            Decimal(value),
            Decimal(0),
            Decimal(0),
            Decimal(0),
            (),
            digest + "/nav",
        )
        for day, value in [(first, 100), (last, 110)]
    )
    period = ActivityPeriod(
        start=last,
        end=last,
        generated_raw="synthetic",
        net_assets=navs,
        cash=(),
        movements=(),
        fills=(),
        recurring_raw="",
        opening_equity=Decimal(100),
        external_flow_base=Decimal(0),
        time_weighted_return=Decimal(10),
        has_external_flows=False,
    )
    activity = AccountActivity(
        "fixture-account", "paper", "USD", None, digest, (period,)
    )
    instance = SimpleNamespace(
        account_digest=activity.account_digest,
        environment="paper",
        currency="USD",
        calendar="XNYS",
    )
    settings = SimpleNamespace(storage_root=tmp_path)
    root = tmp_path / "trading_statements/paper/fixture-account/reports" / digest
    root.mkdir(parents=True)
    path = root / "report.xml"
    path.write_bytes(raw)
    received = "2026-12-11T01:00:00+00:00"
    selected = [dict(sha256=digest, received_at=received)]
    receipt = dict(**selected[0], account_digest=instance.account_digest)
    write_json(root / "manifest.json", receipt)
    monkeypatch.setattr(sources, "parse_activity", lambda *_: activity)
    periods, fills = sources.performance_facts(settings, instance, selected)
    assert len(periods) == 1 and fills == []
    assert periods[0].return_percent == Decimal(10)
    assert periods[0].observed_at == datetime.fromisoformat(received)
    periods.clear()
    assert len(sources.performance_facts(settings, instance, selected)[0]) == 1
    later = "2026-12-11T02:00:00+00:00"
    write_json(root / "manifest.json", {**receipt, "received_at": later})
    with pytest.raises(ValueError, match="接收清单不符"):
        sources.performance_facts(settings, instance, selected)
    selected[0]["received_at"] = later
    assert sources.performance_facts(settings, instance, selected)[0][
        0
    ].observed_at == datetime.fromisoformat(later)
    previous = path.stat()
    path.write_bytes(raw.replace(b"synthetic", b"corrupted"))
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
    with pytest.raises(ValueError, match="原件发生改写"):
        sources.performance_facts(settings, instance, selected)


def calculate(opening, closing, events, *, total=None):
    """以同一个账户日创建可追溯的资金和估值证据。"""
    start = datetime(2025, 3, 3, tzinfo=UTC)
    end = start + timedelta(days=1)
    flows = tuple(
        ExternalFlowValuation(
            str(i),
            start + timedelta(hours=i + 1),
            Decimal(after - before),
            Decimal(before),
            Decimal(after),
            "JPY",
        )
        for i, (before, after) in enumerate(events)
    )
    period = AccountReturnPeriod(
        start,
        end,
        Decimal(opening),
        Decimal(closing),
        None,
        Decimal(total) if total is not None else sum(event.amount for event in flows),
        end,
        "JPY",
        "test-statement",
        True,
        flows,
    )
    points = [
        dict(at=start.isoformat(), equity=opening),
        dict(at=end.isoformat(), equity=closing),
    ]
    return period, account_return_path(points, [period], start, "JPY", end)


@pytest.mark.parametrize(
    "opening, closing, events, amount, percent",
    [
        (1000000, 1500000, [(1000000, 1500000)], 0, 0),
        (1000000, 2420000, [(1100000, 2200000)], 320000, 21),
        (100, 99, [(100, 200), (180, 80)], -1, 11.375),
    ],
)
def test_time_weighted_flow_boundaries(opening, closing, events, amount, percent):
    """逐笔按前后估值连乘，抵消的存取仍会改变收益基数。"""
    _, result = calculate(opening, closing, events)
    assert result["pnl"] == amount
    assert result["change_percent"] == pytest.approx(percent)
    assert result["return_verified"]


def test_amount_survives_missing_boundary_and_future_receipt():
    """同币种外部资金总额足以核实损益金额，百分比仍需要完整边界。"""
    period, result = calculate(1000000, 2420000, [], total=1100000)
    assert result["pnl"] == 320000 and result["change_percent"] is None
    assert result["pnl_as_of"] == period.end_at.isoformat()
    points = [
        dict(at=period.start_at.isoformat(), equity=1000000),
        dict(at=period.end_at.isoformat(), equity=2420000),
    ]
    late = replace(period, observed_at=period.end_at + timedelta(days=1))
    assert (
        account_return_path(points, [late], period.start_at, "JPY", period.end_at)[
            "pnl"
        ]
        is None
    )


def test_flow_identity_currency_and_order_are_verified():
    """来源重复、错币或迟于该期间的估值均须拒绝。"""
    p, _ = calculate(100, 150, [(100, 150)])
    f = p.flow_valuations[0]
    for invalid in [
        (f, f),
        (replace(f, currency="USD"),),
        (replace(f, at=p.end_at + timedelta(seconds=1)),),
    ]:
        with pytest.raises(ValueError):
            replace(p, flow_valuations=invalid)
