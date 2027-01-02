"""原生测试器补录前后，实验复盘必须读取同一次运行的同源证据。"""

import json
import shutil
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from qrs.api.queries.service import QueryService
from qrs.config import get_settings
from qrs.experiment.artifacts.external_bundle import (
    attach_external_observations,
    import_external_bundle,
)
from qrs.experiment.artifacts.external_registration import _normalized_plan
from qrs.experiment.backtest.engines.mt5.to_bundle import (
    convert_mt5_to_bundle,
    validate_prices,
)
from qrs.experiment.definition.index import Registry
from qrs.experiment.query import market_review, mt5_review
from qrs.io import read_json

SAMPLES = (
    Path(__file__).resolve().parents[4]
    / ".agents/skills/qrs-backtest-ingest/examples/mt5-synthetic"
)


def _bundle(out, *, daily, bars=None, performance=None):
    """用发行包自带的合成原件执行正式转换。"""
    sample = SAMPLES / "eur"
    identity = read_json(sample / "identity.json")
    if performance:
        identity["performance"] = performance
    convert_mt5_to_bundle(
        sample / "report.json",
        sample / "deals.csv",
        identity,
        out,
        registration_path=SAMPLES / "mt5_strategies.json",
        submission_path=sample / "submission.json",
        account_path=sample / "account.csv" if daily else None,
        bars_path=(bars or sample / "bars.csv") if daily else None,
        replay_report_path=sample / "replay-report.json" if daily else None,
        replay_deals_path=sample / "replay-deals.csv" if daily else None,
    )
    return out


@pytest.fixture
def setup_mt5():
    """将合成策略登记在测试专用存储。"""
    settings = get_settings()
    registry = Registry(settings)
    shutil.copy(SAMPLES / "mt5_strategies.json", settings.storage_root)
    return settings, registry, QueryService(settings, registry)


def test_same_run_after_observations(tmp_path, setup_mt5):
    """仅成交阶段保留原始票据，补录日账后启用同一运行的行情和实仓。"""
    settings, registry, query = setup_mt5
    original = import_external_bundle(
        settings,
        registry,
        _bundle(tmp_path / "trades", daily=False),
        allow_trades_only=True,
    )
    rid = original["run_id"]
    caps, _ = market_review.run_review_source(query, rid)
    assert not caps.available and not caps.has_daily_equity
    assert not market_review.run_intraday_equity(query, rid, "day").available
    fills = query.run_activity(rid, detail=True, fills_only=True)
    assert [(r.side, r.position_effect) for r in fills.items] == [
        ("buy", "开多"),
        ("sell", "平多"),
    ]
    attached = attach_external_observations(
        settings, registry, rid, _bundle(tmp_path / "daily", daily=True)
    )
    assert (rid, original["experiment_id"]) == (
        attached["run_id"],
        attached["experiment_id"],
    )
    caps, _ = market_review.run_review_source(query, rid)
    assert caps.available and caps.time_basis == "server_clock" and not caps.timezone
    assert caps.has_daily_positions and not caps.has_intraday_equity
    page = market_review.run_review_candles(
        query, rid, interval="1h", direction="forward", limit=1
    )
    assert page.has_more_after and not page.has_more_before
    assert page.bars[0].volume is None
    assert page.activity.points[0].date == "2024-01-02T09:00:00"
    assert page.activity.points[0].buy_count == 1
    anchored = market_review.run_review_candles(
        query, rid, interval="1h", end="2024-01-02T09:00:00.001"
    )
    assert anchored.bars == page.bars
    day = market_review.run_intraday_equity(query, rid, "day")
    assert day.total_turnover == attached["metrics"]["total_turnover"] == 4062
    assert day.cumulative_turnover_ratio_percent == pytest.approx(
        100 * (2006 / 10000 + 2056 / 10019)
    )
    assert [p.equity for p in day.points] == [10019, 10046.5, 10046.5]
    assert [p.pnl for p in day.points] == [19, 27.5, 0]
    assert [p.net_position for p in day.points] == [2, 0, 0]
    actual = market_review.run_review_positions(query, rid)
    assert [r["weights"][0]["quantity"] for r in actual["rows"]] == [2, 0, 0]
    path = (
        registry.get_run_path(rid)
        / "external-view/observation-bundle/raw/native-bars.csv"
    )
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="摘要"):
        market_review.run_review_candles(query, rid, interval="1h")
    assert (
        market_review.run_intraday_equity(query, rid, "day").points[0].equity == 10019
    )


def test_missing_high_low_and_frozen_performance(tmp_path, setup_mt5):
    """无高低价不造柱，账户口径由事前登记明确约定。"""
    settings, registry, query = setup_mt5
    plan = read_json(SAMPLES / "prospective/plan.json")
    plan["performance"] = {"periods_per_year": 252, "annual_risk_free_rate": 0.02}
    performance = _normalized_plan(plan)["performance"]
    bars = tmp_path / "quotes.csv"
    bars.write_text(
        "\n".join(
            ",".join(row.split(",")[:5] + row.split(",")[-1:])
            for row in (SAMPLES / "eur/bars.csv").read_text().splitlines()
        )
        + "\n"
    )
    result = import_external_bundle(
        settings,
        registry,
        _bundle(tmp_path / "daily", daily=True, bars=bars, performance=performance),
    )
    caps, _ = market_review.run_review_source(query, result["run_id"])
    assert not caps.available and caps.has_daily_equity
    assert result["metrics"]["annual_risk_free_rate"] == 0.02
    assert result["metrics"]["periods_per_year"] == 252
    with pytest.raises(ValueError, match="高低价"):
        validate_prices({"open": "2", "close": "2", "high": "1", "low": "1"})


def test_server_clock_aggregation_and_gap():
    """会话末尾的实有短柱可展示，盘中缺失半根不合成。"""

    def at(clock):
        """本样本无偏移。"""
        return datetime.fromisoformat("2024-01-02T" + clock)

    source = dict(
        source_id="run",
        revision="run",
        intervals=["15m", "30m"],
        native_interval="15m",
        start=at("00:00").isoformat(),
        end=at("20:00").isoformat(),
        observations={at("00:00").date(): at("16:44")},
        bars=pd.DataFrame(
            [
                (at("09:00"), at("09:15"), 4, 6, 3, 5),
                (at("09:15"), at("09:30"), 5, 7, 2, 6),
                (at("10:00"), at("10:15"), 6, 7, 4, 5),
                (at("16:30"), at("16:45"), 5, 6, 4, 5),
            ],
            columns=["time", "until", "open", "high", "low", "close"],
        ).set_index("time"),
    )
    result = mt5_review.candles(source, interval="30m")
    assert [(b.open, b.high, b.low, b.close) for b in result.bars] == [
        (4, 7, 2, 6),
        (5, 6, 4, 5),
    ]
    assert result.bars[-1].close_at == at("16:45").isoformat()
    assert result.gaps == [at("10:00").isoformat()]
    with pytest.raises(ValueError, match="钟面"):
        mt5_review.candles(source, interval="15m", start=at("09:00").isoformat() + "Z")


def test_posthoc_projection_only_for_selected_runs(tmp_path, setup_mt5):
    """旧回执不变，复算可重建、可撤回，原生夏普独立展示。"""
    settings, registry, _ = setup_mt5
    result = import_external_bundle(
        settings, registry, _bundle(tmp_path / "daily", daily=True)
    )
    rid, eid = result["run_id"], result["experiment_id"]
    settings = replace(settings, workspace_root=tmp_path)
    config = settings.config_root / "experiments" / "mt5-posthoc.json"
    config.parent.mkdir(parents=True)

    def projection(reg):
        row = reg.get_experiment(eid)
        views = [
            (
                json.loads(row[k])["representative_variant"]
                or json.loads(row[k])["browser_variant"]
            )["metrics"]
            for k in ("list_json", "summary_json")
        ]
        assert views[0].items() <= views[1].items()
        assert views[0]["annual_return"] is None and views[0]["sharpe_ratio"] is None
        assert views[0]["native_sharpe_ratio"] == result["metrics"][
            "native_metrics"
        ].get("sharpe_ratio")
        return views[0]["posthoc"]

    assert projection(registry) is None
    config.write_text(
        json.dumps(dict(run_ids=[rid], periods_per_year=252, annual_risk_free_rate=0))
    )
    updated = Registry(settings)
    values = projection(updated)
    assert values["annual_return"] == pytest.approx(100 * ((10046.5 / 10000) ** 84 - 1))
    updated.refresh_experiment_summary(eid)
    assert projection(updated) == values
    config.unlink()
    assert projection(Registry(settings)) is None
