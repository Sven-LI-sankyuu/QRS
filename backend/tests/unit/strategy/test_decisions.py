"""验证策略决策在回测工件和复盘指标之间保留原始值。"""

import pytest
from pydantic import ValidationError

from qrs.strategy.decisions import decision_frame
from qrs.strategy.indicator_overlays import decision_overlays


def test_decision_frame_preserves_optional_values() -> None:
    """有动作和无动作的决策混排时，空值仍可通过指标冻结的严格校验。"""
    base = dict(
        decision_at="2026-01-05T21:00:00Z",
        session_date="2026-01-05",
        instrument_id="AAA",
        available_at="2026-01-05T21:00:00Z",
        bar_open_at="2026-01-05T14:30:00Z",
        bar_close_at="2026-01-05T21:00:00Z",
        input_version="demo@1",
        reason_code="donchian_breakout_target",
        context_metrics={"入场通道": 12},
    )
    rows = decision_frame(
        [
            dict(base, decision_id="a", purpose="rebalance", reference_price=12.5),
            dict(base, decision_id="b"),
        ]
    ).to_dict("records")
    assert [(r["purpose"], r["reference_price"]) for r in rows] == [
        ("rebalance", 12.5),
        (None, None),
    ]
    points = decision_overlays(rows, "run", "1d", "raw", "demo@1")
    assert [(p["decision_id"], p["value"]) for p in points] == [("a", 12), ("b", 12)]
    with pytest.raises(ValidationError, match="purpose"):
        decision_frame([dict(base, decision_id="bad", purpose="invalid")])
