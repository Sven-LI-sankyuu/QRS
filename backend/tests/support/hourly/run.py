"""从空目录登记并运行公开小时样本。原生下单与基于原件的独立预期分开。"""

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from qrs.config import get_settings
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import register_experiment
from qrs.experiment.runs.service import execute_experiment
from qrs.io import sha256_file, write_json, write_yaml
from qrs.workspace import initialize_workspace, register

SOURCE = Path(__file__).parent
CLOSES = [100] * 8 + [101, 100, 96, 96, 104, 104]
START = datetime(2026, 12, 8, 16, tzinfo=UTC)
PARAMS = dict(fast=3, slow=8, units=1)


def initialize(root, *, rank=False):
    """每个环境从独立空工作区开始，登记同一份源文件。"""
    initialize_workspace(root)
    os.environ.update(
        QRS_WORKSPACE=str(root),
        QRS_STORAGE_ROOT=str(root / "storage"),
        QRS_RUNTIME_ROOT=str(root / ".runtime"),
    )
    entries = {}
    for kind, key, dest in [
        ("strategy", "hourly_units", "strategies/hourly_units.py"),
        ("data_contract", "hourly_events", "extensions/hourly_events.py"),
        ("hook", "hourly_probe", "deployments/hourly_probe.py"),
    ]:
        (root / dest).parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(
            SOURCE / ("rank.py" if rank and kind == "hook" else kind + ".py"),
            root / dest,
        )
        entries[kind] = {key: dict(source=dest)}
    write_json(root / "qrs-workspace.json", dict(schema_version="1.0", entries=entries))
    settings = get_settings()
    for kind, values in entries.items():
        register(settings, kind, next(iter(values)))
    return settings


def specification(lot):
    """一个单位对应一股或百分之一手，最小量另行校验。"""
    return dict(
        symbol="TEST",
        contract_size=100 if lot else 1,
        volume_min=".01" if lot else "1",
        volume_step=".01" if lot else "1",
        price_tick=".01",
        currency="USD",
        volume_unit="lot" if lot else "unit",
        filling_modes=[1] if lot else [],
    )


def history(root, settings, lot):
    """显式冻结收盘和下一时点报价，检查逐笔买卖数量、资金和最后持仓。"""
    rows = []
    for i, price in enumerate(CLOSES):
        closed = START + timedelta(hours=i)
        for second in (0, 1):
            at = closed + timedelta(seconds=second)
            mark = 100 if second else price
            bar = dict(open=mark, high=mark, low=mark, close=mark, volume=10)
            quote = dict(
                symbol="TEST",
                bid=100,
                ask=100,
                observed_at=at.isoformat(),
                available_volume=10,
            )
            decision = (
                None
                if second
                else dict(
                    signal_at=closed.isoformat(),
                    available_at=closed.isoformat(),
                    input_version=f"hour-{i}",
                    features=dict(
                        symbol="TEST",
                        close=price,
                        interval="1h",
                        opened=(closed - timedelta(hours=1)).isoformat(),
                        closed=closed.isoformat(),
                    ),
                )
            )
            rows.append(
                dict(
                    event_id=f"{i}-{second}",
                    session_date=at.date(),
                    at_time=at,
                    event_json=json.dumps(
                        dict(
                            bars={"TEST": bar},
                            quotes={"TEST": quote},
                            decision=decision,
                        )
                    ),
                )
            )
    frame = pd.DataFrame(rows)
    from hashlib import sha256

    revision = sha256(frame.to_json().encode()).hexdigest()[:16]
    identity = dict(source_id="derived", dataset_id="hourly-fixture", revision=revision)
    folder = (
        settings.data_sources_root
        / "derived/datasets/hourly-fixture/revisions"
        / revision
    )
    if not folder.exists():
        folder.mkdir(parents=True)
        path = folder / "events.parquet"
        frame.to_parquet(path, index=False)
        write_json(
            folder / "manifest.json",
            dict(
                **identity,
                schema_version="hourly-events-1",
                data_kind="cross_frequency_bars",
                files=[dict(path=path.name, rows=len(rows), sha256=sha256_file(path))],
            ),
        )
        write_json(
            folder / "summary.json",
            dict(
                symbol_count=1,
                first_event=rows[0]["at_time"].isoformat(),
                last_event=rows[-1]["at_time"].isoformat(),
            ),
        )
        write_json(
            folder / "quality_report.json",
            dict(
                **identity,
                status="passed",
                exploration_ready=True,
                research_ready=False,
                input_basis="synthetic",
                manifest_sha256=sha256_file(folder / "manifest.json"),
            ),
        )
    spec = specification(lot)
    config = root / "experiments" / ("lots.yaml" if lot else "stock.yaml")
    write_yaml(
        config,
        dict(
            name="小时固定单位合约对照",
            hypothesis="快线严格高于慢线时持有一个标的单位，否则持平。",
            description="使用合成小时收盘柱和独立报价，下一秒生效。全额现金、零费用、无融资，核对两次建仓、一次自然退出及期末估值。",
            strategy_id="hourly_units",
            mode="backtest",
            engine="vnpy",
            strategy_parameters=PARAMS,
            data=dict(
                **identity,
                data_contract="hourly_events",
                start="2026-12-08",
                end_exclusive="2026-12-10",
                frequency="mixed",
                quality_requirement="exploration_ready",
                survivorship_bias="current_constituents",
            ),
            performance=dict(periods_per_year=252, annual_risk_free_rate=0),
            portfolio=dict(
                capital=1000,
                gross_exposure=1,
                max_net_exposure=1,
                sizing_basis="current_equity",
            ),
            cost=dict(commission_rate=0, slippage=0),
            execution=dict(
                contract_size=spec["contract_size"], price_tick=0.01, contract=spec
            ),
        ),
    )
    registry = Registry(settings)
    contract = register_experiment(settings, registry, config)
    (run,) = execute_experiment(settings, registry, contract.experiment_id)
    if run.status.value != "completed":
        raise RuntimeError(run.error)
    path = registry.get_run_path(run.run_id)
    trades = pd.read_parquet(path / "trades.parquet")
    states = pd.read_parquet(path / "account_events.parquet")
    print(contract.experiment_id, run.run_id, path, flush=True)
    print(trades.to_string(index=False), flush=True)
    assert (
        list(trades.volume) == [0.01 if lot else 1] * 3
        and list(trades.price) == [100] * 3
    )
    assert list(states.cash.iloc[[17, 21, 27]]) == [900, 1000, 900]
    assert json.loads(states.iloc[-1].state)["target"] == 1
    return path


if __name__ == "__main__":
    import sys

    root = Path(sys.argv[1]).resolve()
    settings = initialize(root)
    for lot in (False, True):
        history(root, settings, lot)
