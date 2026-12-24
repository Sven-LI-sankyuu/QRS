"""从空目录登记策略、冻结合成事件实验，独立运行四次本地模拟进程。"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pandas as pd

from qrs.config import get_settings
from qrs.io import sha256_file, write_json, write_yaml
from qrs.workspace import initialize_workspace

SYMBOLS = ("AAA", "BBB")
PRICES = [
    (9, 10),
    (10, 10),
    (10, 10),
    (10, 10),
    (11, 13),
    (11, 13),
    (11, 14),
    (11, 14),
    (11, 14),
]


def cli(*args, stream=None):
    """使用当前解释器和全新工作区，禁止外部券商。"""
    return subprocess.run(
        [sys.executable, "-m", "qrs.cli.app", *map(str, args)],
        input=stream,
        text=True,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def initialize(root):
    """只登记两份样本源文件，拒绝复用已有目录。"""
    initialize_workspace(root)
    os.environ.update(
        QRS_WORKSPACE=str(root),
        QRS_STORAGE_ROOT=str(root / "storage"),
        QRS_RUNTIME_ROOT=str(root / ".runtime"),
    )
    entries = {}
    for kind, key, dest in [
        ("strategy", "timed_rotation", "strategies/rotation.py"),
        ("data_contract", "rotation_events", "extensions/events.py"),
    ]:
        (root / dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).with_name(kind + ".py"), root / dest)
        entries[kind] = {key: dict(source=dest)}
    write_json(root / "qrs-workspace.json", dict(schema_version="1.0", entries=entries))
    for k, v in entries.items():
        cli("workspace", "register", k, next(iter(v)))


def sample(i, at):
    """按已完成分钟选强者，最后一笔故意保持卖一高于限价。"""
    close = dict(zip(SYMBOLS, PRICES[i], strict=True))
    quotes = {}
    bars = {}
    for symbol, price in close.items():
        mark = price + int(symbol == "BBB" and i >= 6)
        quotes[symbol] = dict(
            symbol=symbol,
            bid=mark,
            ask=mark,
            observed_at=at.isoformat(),
            available_volume={1: 0, 2: 2, 3: 3}.get(i, 10),
        )
        bars[symbol] = dict(open=mark, high=mark, low=mark, close=mark, volume=10)
    decision = (
        dict(
            signal_at=at.isoformat(),
            available_at=at.isoformat(),
            input_version=f"minute-{i}",
            features=dict(closes=close, valid_seconds=8 if i == 6 else 180),
        )
        if i in (0, 1, 4, 6)
        else None
    )
    return dict(bars=bars, quotes=quotes, decision=decision)


def history(root):
    """固定样本和价格边界，走真实登记与执行，读取账户结果。"""
    from qrs.experiment.definition.index import Registry
    from qrs.experiment.definition.service import register_experiment
    from qrs.experiment.runs.service import execute_experiment

    settings = get_settings()
    registry = Registry(settings)
    start = datetime(2026, 12, 9, 14, 31, tzinfo=UTC)
    rows = []
    for i, _ in enumerate(PRICES):
        at = start + timedelta(minutes=i)
        if i == 7:
            at = start + timedelta(minutes=6, seconds=1)
        item = sample(i, at)
        rows.append(
            dict(
                event_id=str(i),
                session_date=at.date(),
                at_time=at,
                event_json=json.dumps(item),
            )
        )
    frame = pd.DataFrame(rows)
    assert frame["at_time"].is_monotonic_increasing and frame.event_id.is_unique
    revision = hashlib.sha256(frame.to_json().encode()).hexdigest()[:16]
    identity = dict(
        source_id="derived", dataset_id="rotation-fixture", revision=revision
    )
    folder = (
        settings.data_sources_root
        / "derived/datasets/rotation-fixture/revisions"
        / revision
    )
    folder.mkdir(parents=True)
    path = folder / "events.parquet"
    frame.to_parquet(path, index=False)
    write_json(
        folder / "manifest.json",
        dict(
            **identity,
            schema_version="rotation-events-1",
            data_kind="cross_frequency_bars",
            files=[dict(path=path.name, rows=len(rows), sha256=sha256_file(path))],
        ),
    )
    write_json(
        folder / "summary.json",
        dict(
            symbol_count=len(SYMBOLS),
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
    config = root / "experiments/rotation.yaml"
    write_yaml(
        config,
        dict(
            name="合成双资产轮换",
            hypothesis="两只资产强弱反转时退出，未触及限价时等待到期",
            description="用匿名分钟和显式双边检查交易数量、止损、退出、过期和日终现金。历史使用下一根真实输入的成交模型，不推断真实收益。",
            strategy_id="timed_rotation",
            mode="backtest",
            engine="vnpy",
            strategy_parameters=dict(quantity=5, stop=9),
            data=dict(
                **identity,
                data_contract="rotation_events",
                start="2026-12-09",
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
            execution=dict(contract_size=1, price_tick=0.01),
        ),
    )
    contract = register_experiment(settings, registry, config)
    (run,) = execute_experiment(settings, registry, contract.experiment_id)
    if run.status.value != "completed":
        raise RuntimeError(run.error)
    result = registry.get_run_path(run.run_id)
    trades = pd.read_parquet(result / "trades.parquet")
    cash = pd.read_parquet(result / "equity.parquet").iloc[-1]["cash"]
    signals = pd.read_parquet(result / "signals.parquet")
    stops = signals[signals.order_type == "stop"]
    assert list(zip(stops.action, stops.quantity.astype(int), strict=True)) == [
        ("submit", 2),
        ("replace", 5),
        ("cancel", 5),
    ]
    assert (
        stops.target_client_order_id.tolist()[1:] == stops.client_order_id.tolist()[:2]
    )
    orders = pd.read_parquet(result / "orders.parquet")
    assert len(orders[orders.price == 9]) == 1
    pending = orders[orders.vt_symbol == "BBB.SMART"]
    assert (
        len(pending) == 1
        and pending.iloc[0].traded == 0
        and pending.iloc[0].status == "Cancelled"
    )
    assert (
        list(zip(trades.price, trades.volume, strict=True))
        == [(10, 2), (10, 3), (11, 5)]
        and cash == 1005
    ), (trades, cash)
    return dict(
        experiment=contract.experiment_id,
        run=run.run_id,
        fills=len(trades),
        cash=float(cash),
    )


def deploy(root, *, overnight=False):
    """冻结独立本地账户，第一次持仓且已有保护时正常停机，再用同一发布重启。"""
    from qrs.deployment.definition.manifest import load_deployment_manifest

    account = "sample-" + uuid4().hex
    path = root / "deployments/rotation/deployment.yaml"
    path.parent.mkdir(parents=True)
    name = "rotation-local"
    symbols = {
        s: dict(
            symbol=s,
            contract_size=1,
            volume_min=1,
            volume_step=1,
            price_tick="0.01",
            currency="USD",
        )
        for s in SYMBOLS
    }
    if overnight:
        for spec in symbols.values():
            spec.update(arca_source="anonymous", arca_segments=["overnight"])
    write_yaml(
        path,
        dict(
            deployment_id=name,
            release_id="rotation-v1",
            strategy_id="timed_rotation",
            strategy_parameters=dict(quantity=5, stop=9),
            symbols=list(SYMBOLS),
            environment="paper",
            account_digest=hashlib.sha256(account.encode()).hexdigest()[:20],
            broker=dict(
                kind="paper_sim",
                parameters=dict(
                    database="../../storage/rotation/broker.db",
                    account_id=account,
                    initial_cash="1000",
                    session_timezone="America/New_York",
                    symbols=symbols,
                ),
            ),
            risk_limits=dict(
                max_order_notional=100,
                max_quote_age_seconds=300,
                max_daily_loss_fraction=0.5,
                max_drawdown_fraction=0.5,
            ),
            observation_only=False,
            execution_policy=dict(allow_order_submission=True),
        ),
    )
    cli("deployment", "register-manifest", path, "--name", "匿名轮换")
    cli("deployment", "set-state", name, "active", "--reason", "独立本地模拟验收")
    release = root / "storage/rotation/release"
    if overnight:
        from unittest.mock import patch

        from qrs.brokers.adapters.simulated.broker import PaperSimBroker
        from qrs.deployment.releases.releases import prepare_release

        with patch.object(
            PaperSimBroker,
            "submit_order",
            autospec=True,
            side_effect=AssertionError("意外发送"),
        ) as send:
            try:
                prepare_release(get_settings(), path, release)
            except ValueError as error:
                reason = str(error)
                assert "ARCX overnight" in reason and "stop" in reason, reason
            else:
                raise AssertionError("缺夜间止损能力仍可冻结")
            send.assert_not_called()
            assert not release.exists()
            return dict(stage="prepare-release", reason=reason, writes=send.call_count)
    receipt = json.loads(cli("deployment", "prepare-release", path, release))
    cli("deployment", "account-owner", path, "claim", "--confirm")
    manifest = load_deployment_manifest(path)
    assert manifest.broker.kind == "paper_sim" and manifest.environment == "paper"
    broker = manifest.create_broker(get_settings())
    origin = datetime.now(UTC) - timedelta(seconds=1)
    coverage = []
    line = None
    protection_id = None
    for indices in (range(3), range(3, 4), range(4, 7), range(7, len(PRICES))):
        stream = [line] if line else []
        at = datetime.now(UTC) - timedelta(milliseconds=50)
        for i in indices:
            item = sample(i, at + timedelta(milliseconds=i))
            line = json.dumps(
                dict(
                    event_id=f"rotation-{i}",
                    quotes=list(item["quotes"].values()),
                    decision=item["decision"],
                )
            )
            stream.append(line)
        cli(
            "deployment",
            "run-release",
            release,
            receipt["sha256"],
            "--confirm",
            stream="\n".join(stream) + "\n",
        )
        broker.connect()
        try:
            fills = [
                (r.symbol, int(r.quantity), float(r.price))
                for r in broker.fetch_statement_entries(origin, datetime.now(UTC))
                if r.kind == "fill"
            ]
            cash = broker.account_snapshot().cash
            orders = broker.order_history()
            if indices.start in {0, 3}:
                expected = 2 if indices.start == 0 else 5
                active = broker.open_orders()
                (stop,) = [o for o in active if o.request.order_type == "stop"]
                assert stop.request.quantity == expected and stop.request.reduce_only
                assert stop.request.stop_price == 9 and stop.state == "open"
                if protection_id is not None:
                    assert protection_id == stop.order_id
                protection_id = stop.order_id
                assert len(active) == (2 if expected == 2 else 1)
                assert broker.positions()[0].quantity == expected
                assert (
                    fills
                    == [("AAA", 2, 10), ("AAA", 3, 10)][: 1 if expected == 2 else 2]
                )
                assert cash == 1000 - expected * 10
                coverage.append([expected, int(stop.request.quantity), int(cash)])
            else:
                assert (
                    fills == [("AAA", 2, 10), ("AAA", 3, 10), ("AAA", -5, 11)]
                    and cash == 1005
                ), (fills, cash)
                if indices.start == 4:
                    (pending,) = broker.open_orders()
                    assert (
                        pending.request.symbol == "BBB"
                        and not pending.filled_quantity
                        and not broker.positions()
                    )
                    remaining = (
                        pending.request.submit_before - datetime.now(UTC)
                    ).total_seconds()
                    time.sleep(max(0, remaining) + 0.05)
                    continue
                assert not broker.open_orders() and not broker.positions()
                assert any(
                    o.request.symbol == "BBB" and o.state == "canceled" for o in orders
                )
        finally:
            broker.disconnect()
    return dict(
        release=receipt["sha256"], fills=fills, cash=float(cash), coverage=coverage
    )


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    initialize(root)
    if sys.argv[2:] == ["--overnight"]:
        print(json.dumps(deploy(root, overnight=True), ensure_ascii=False))
    else:
        print(json.dumps(dict(history=history(root), paper=deploy(root))))
