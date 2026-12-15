"""通过正式离线CLI与实验账本验收五因子发现、退市补偿和增量消融。"""

import json
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
from typer.testing import CliRunner

from qrs.api.queries import QueryService
from qrs.cli.app import app
from qrs.cli.factor_research import CASE1_FACTORS, _parameters
from qrs.config import get_settings
from qrs.data.research.frames import panel_frames
from qrs.data.research.pit_panel import PITDataPanel
from qrs.experiment.definition.index import Registry
from qrs.factor.evaluation.statistics import _forward_returns
from qrs.io import read_json


def _strict_json(text):
    """拒绝非标准JSON常量，防止NaN或Infinity泄入正式报告。"""

    def invalid(value):
        """遇到非标准数值立即暴露。"""
        raise ValueError(value)

    return json.loads(text, parse_constant=invalid)


def test_case1_offline_cli_freezes_registers_and_exposes_real_artifacts(
    tmp_path, monkeypatch, measure_stage
):
    """从seed到目录查询核对真实工件与手算退市标签，所有网络访问均阻断。"""
    root = tmp_path / "case1"
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(root))
    runner = CliRunner()
    with patch("socket.socket.connect", side_effect=AssertionError("离线研究禁止联网")):
        seed = runner.invoke(app, ["demo", "seed"])
        assert seed.exit_code == 0, seed.output
        metadata = _strict_json(seed.output)
        assert metadata["version"] == "synthetic-research-v2"
        with measure_stage("screen"):
            screen = runner.invoke(
                app, ["factor", "screen", "--demo", "--neutralize-industry", "--json"]
            )
        assert screen.exit_code == 0, screen.output
        report = _strict_json(screen.output)
        assert set(report["factors"]) == set(CASE1_FACTORS)
        assert report["audit"]["classic_registered_count"] == 20
        assert report["audit"]["defined_test_count"] == 15
        assert report["audit"]["delisting_event_count"] == 1
        assert len(report["screening"]) == 15
        for row in report["screening"]:
            assert 0 <= row["pvalue"] <= row["qvalue"] <= 1
        for factor in report["factors"].values():
            assert len(factor["decay_profile"]) == 3
            for horizon, metric in factor["horizons"].items():
                assert metric["period_count"] > 300
                assert metric["rank_ic_nw_tstat"] is not None
                assert metric["delisting_injected_count"] == int(horizon)
                assert "breakeven_cost_bps" in metric
                if metric["cost_scenarios"]:
                    assert len(metric["cost_scenarios"]) == 5
                    assert metric["cost_period_count"] <= metric["period_count"]
        settings = get_settings()
        registry = Registry(settings)
        directory = registry.get_run_path(report["run_id"])
        manifest = read_json(directory / "manifest.json")
        assert manifest["mode"] == "research"
        actual = pd.read_parquet(directory / "factors.parquet")
        assert (
            actual.loc[actual.stage.eq("processed"), "neutralization_status"]
            .eq("neutralized")
            .any()
        )
        facts = read_json(directory / "factor_metrics.json")
        assert facts["deep_research"] == {
            key: value
            for key, value in report.items()
            if key not in {"experiment_id", "run_id", "status"}
        }
        assert (
            QueryService(settings, registry).factor("classic_roe")["factor_id"]
            == "classic_roe"
        )
        parameters = _parameters(
            settings, True, None, None, False, False, False, False, None
        )
        panel = PITDataPanel(settings, parameters.pit_panel)
        frames = panel_frames(panel)
        labels = _forward_returns(
            frames, parameters.evaluation, panel.delisting_returns
        )
        event_day = metadata["delisted_at"]
        symbol_frame = frames["SYN15"]
        last_index = symbol_frame.index[symbol_frame.date.lt(event_day)][-1]
        signal_index = last_index - 1
        decision = pd.Timestamp(symbol_frame.date.iloc[signal_index]).date()
        row = labels.loc[
            labels.date.eq(decision) & labels.instrument_id.eq("SYN15")
        ].iloc[0]
        assert row.forward_return_1 == pytest.approx(-0.35)
        with measure_stage("ablation"):
            spread = runner.invoke(app, ["factor", "ablation", "--demo", "--json"])
        assert spread.exit_code == 0, spread.output
        ablation = _strict_json(spread.output)
        assert ablation["experiment_id"] != report["experiment_id"]
        assert ablation["ablation"]["baseline_keys"] == ["classic_mom_12_1"]
        assert len(ablation["ablation"]["candidates"]) == 4
        for candidate in ablation["ablation"]["candidates"].values():
            assert candidate["orthogonal_period_count"] > 300
            assert candidate["orthogonal_nw_tstat"] is not None
            assert "net_sharpe_delta" in candidate
        assert registry.get_experiment_path(report["experiment_id"]).is_dir()
        assert Path(registry.get_run_path(ablation["run_id"])).is_dir()
