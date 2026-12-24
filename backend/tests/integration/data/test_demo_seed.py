"""通过正式 CLI 与读取器验证零密钥演示、拆股、披露延迟及确定性。"""

import json

import pandas as pd
from support.data_fixtures import make_panel
from typer.testing import CliRunner

from qrs.cli.app import app
from qrs.config import settings_scope
from qrs.data.assets.demo.demo_fixture import synthetic_tables


def test_demo_cli_and_repeated_seed_preserve_revision(demo_settings, monkeypatch):
    """CLI 可直接读取同一存储，force 再验仍保持全部输入版本。"""
    settings, metadata = demo_settings
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(settings.storage_root))
    with settings_scope(settings):
        result = CliRunner().invoke(app, ["demo", "seed", "--force"])
    assert result.exit_code == 0, result.output
    repeated = json.loads(result.output)
    assert (
        repeated["feeds"] == metadata["feeds"]
        and repeated["universe"] == metadata["universe"]
    )
    assert (
        make_panel(
            demo_settings, start="2024-01-02", end_exclusive="2024-01-05"
        ).prices.shape[0]
        == 48
    )


def test_splits_disclosure_lags_and_deterministic_tables():
    """拆股事件为二比一，财务延后 30 至 45 天披露，固定种子表逐元素一致。"""
    first, members, meta = synthetic_tables()
    second, other_members, other_meta = synthetic_tables()
    for feed_id in first:
        pd.testing.assert_frame_equal(first[feed_id], second[feed_id], check_exact=True)
    pd.testing.assert_frame_equal(members, other_members, check_exact=True)
    assert meta == other_meta
    prices = first["demo.us_equity.1d.raw"]
    split = prices.loc[
        prices.symbol.eq(meta["split_symbol"]) & prices.date.eq(meta["split_at"])
    ].iloc[0]
    assert split.split_numerator == 2 and split.split_denominator == 1
    facts = first["demo.us_financial_facts"]
    facts = facts.loc[~facts.metric.eq("shares")]
    lag = (
        facts.reported_at.dt.tz_convert("America/New_York")
        .dt.tz_localize(None)
        .dt.normalize()
        - pd.to_datetime(facts.period_end)
    ).dt.days
    assert lag.between(30, 45).all()
