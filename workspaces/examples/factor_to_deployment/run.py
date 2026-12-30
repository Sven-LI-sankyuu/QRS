"""从空工作区经正式 CLI 完成双因子研究、发布、回测和可恢复本地模拟。

默认使用 CC0 公开美股样本的无分红拆股窗口；--synthetic 使用确定性工程夹具。
所有原件、回执和逐项核对结果保存在给定工作区。
"""

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from qrs.cli.output import failure_summary
from qrs.config import get_settings
from qrs.data.assets.feeds import DataFeedDefinition
from qrs.deployment.controls.kill_switch import deployment_kill_switch
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.experiment.definition.index import Registry
from qrs.io import read_json, write_json, write_yaml
from qrs.optional_dependencies import require_optional
from qrs.strategy.implementations.multi_factor_rank import (
    MultiFactorRankParameters,
    MultiFactorRankStrategy,
)


def cli(*arguments, stream=None, structured=True):
    """以当前解释器调用正式入口，失败时提取可核查的回执。"""
    result = subprocess.run(
        [sys.executable, "-m", "qrs.cli.app", *map(str, arguments)],
        input=stream,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        root = Path(os.environ.get("QRS_WORKSPACE", "."))
        raise RuntimeError(
            failure_summary(result.stdout, result.stderr, root, result.returncode)
        )
    return json.loads(result.stdout) if structured else result.stdout


def experiment(root, name, config):
    """登记并执行一个独立实验，任何失败直接中止。"""
    config = {
        **config,
        "name": {
            "study": "动量与低波动：原值研究",
            "computed": "动量与低波动：同源重算回测",
            "published": "动量与低波动：发布值回测",
        }[name],
    }
    path = root / "experiments" / (name + ".yaml")
    write_yaml(path, config)
    receipt = cli("experiment", "register", path)
    runs = cli("experiment", "run", receipt["experiment_id"])
    run = runs[0]
    if run["status"] != "completed":
        raise ValueError(f"实验未完成 {run['run_id']} {run['status']}")
    return receipt["experiment_id"], run["run_id"]


def inputs(root, synthetic=False):
    """发布自有无公司行动样本，研究价与撮合价逐值相同。"""
    definition = DataFeedDefinition(
        feed_id="sample.us_equity.1d.raw",
        name="无公司行动的公开合成日线" if synthetic else "公开美股固定窗口",
        provider="sample",
        topic="us_equity",
        data_kind="equity_bars",
        frequency="1d",
        price_adjustment="total_return",
        time_basis="session_close",
    )
    path = root / "data_sources/feed.json"
    write_json(path, definition.model_dump(mode="json"))
    cli("data", "register-feed", path, structured=False)
    calendar = xcals.get_calendar("XNYS", start="2024-01-01", end="2024-03-01")
    days = calendar.sessions_in_range("2024-01-02", "2024-02-16")
    rows = []
    for i, symbol in enumerate(("SYN_A", "SYN_B", "SYN_C")):
        for j, day in enumerate(days):
            close = round(
                50 + i * 10 + j * (i + 1) * 0.15 + np.sin(j * (i + 1)) * (i + 1), 2
            )
            at = calendar.session_close(day)
            record = dict(
                symbol=symbol,
                timestamp=at,
                available_at=at,
                volume=10000.0,
                dividends=0.0,
                split_numerator=1.0,
                split_denominator=1.0,
            )
            for field in (
                "open",
                "high",
                "low",
                "close",
                "raw_open",
                "raw_high",
                "raw_low",
                "raw_close",
                "adjclose",
            ):
                record[field] = close
            rows.append(record)
    frame = pd.DataFrame(rows)
    if not synthetic:
        raw = pd.read_csv(Path(__file__).with_name("prices.csv"))
        provenance = read_json(Path(__file__).with_name("source.json"))
        if (
            hashlib.sha256(
                Path(__file__).with_name("prices.csv").read_bytes()
            ).hexdigest()
            != provenance["sample_sha256"]
        ):
            raise ValueError("公开行情样本摘要损坏")
        write_json(root / "data_sources/source.json", provenance)
        frame = raw.copy()
        market_calendar = xcals.get_calendar(
            "XNYS", start="2017-01-01", end="2017-03-01"
        )
        frame["timestamp"] = [market_calendar.session_close(day) for day in frame.date]
        frame["available_at"] = frame.timestamp
        for field in ("open", "high", "low", "close"):
            frame["raw_" + field] = frame[field]
        frame["adjclose"] = frame.close
        frame["dividends"], frame["split_numerator"], frame["split_denominator"] = (
            0.0,
            1.0,
            1.0,
        )
    batch, contract = (
        root / "data_sources/prices.parquet",
        root / "data_sources/contract.json",
    )
    frame.to_parquet(batch, index=False)
    write_json(contract, definition.contract())
    saved = cli(
        "data",
        "merge",
        definition.feed_id,
        "--batch",
        batch,
        "--contract",
        contract,
        "--eligibility",
        "research",
    )
    return frame, dict(
        feed_id=definition.feed_id,
        revision=saved["revision"],
        symbols=sorted(frame.symbol.unique()),
        start=frame.timestamp.min().tz_convert("America/New_York").date().isoformat(),
        end_exclusive=(
            frame.timestamp.max().tz_convert("America/New_York").date()
            + timedelta(days=1)
        ).isoformat(),
        availability_policy="session_close",
        survivorship_bias="fixed_scope",
    )


ACCOUNT = "factor-rank-paper"
MANIFEST = "deployments/rank/deployment.yaml"


def checked_registry(root, digest):
    """仅允许本次空工作区中登记的独占模拟账户。"""
    settings = get_settings()
    if settings.workspace_root != root or settings.storage_root != root / "storage":
        raise ValueError(f"模拟工作区不符 {root}")
    registry = Deployments(settings)
    item = registry.get(ACCOUNT)
    if (
        item.deployment_id != ACCOUNT
        or item.environment != "paper"
        or item.account_digest != digest
        or item.metadata.get("broker_kind") != "paper_sim"
        or item.metadata.get("broker_manifest") != MANIFEST
    ):
        raise ValueError(f"模拟部署登记身份不符 {ACCOUNT} {digest}")
    return registry


def finish_paper(root, digest):
    """依次停单、暂停并独立回读，任何一步失败都保留其他结果。"""
    report = dict(
        deployment=ACCOUNT,
        account_digest=digest,
        kill_switch="unverified",
        lifecycle="unverified",
    )
    errors = []
    for step in ("halt", "pause", "kill_switch", "lifecycle"):
        try:
            registry = checked_registry(root, digest)
            if step == "halt":
                cli("deployment", "halt", ACCOUNT, "--reason", "一次性模拟退出")
            elif step == "pause":
                cli(
                    "deployment",
                    "set-state",
                    ACCOUNT,
                    "paused",
                    "--reason",
                    "一次性模拟退出",
                )
            elif step == "kill_switch":
                state = deployment_kill_switch(registry.settings, ACCOUNT).status()
                report.update(kill_switch=state.state, reason=state.reason)
            else:
                report["lifecycle"] = registry.control(ACCOUNT)["state"]
        except BaseException as error:
            errors.append(f"{step} {type(error).__name__} {error}")
    report["errors"] = errors
    write_json(root / "cleanup.json", report)
    if errors or report["kill_switch"] != "halted" or report["lifecycle"] != "paused":
        raise RuntimeError(f"模拟退出核对失败 {report}")
    return report


@contextmanager
def active_paper(root, digest):
    """在发送激活命令前绑定清理责任，保留激活或后续阶段的原始异常。"""
    registry = checked_registry(root, digest)
    manifest = load_deployment_manifest(root / MANIFEST)
    if (
        manifest.deployment_id != ACCOUNT
        or manifest.account_digest != digest
        or manifest.environment != "paper"
        or manifest.broker.kind != "paper_sim"
        or manifest.broker.parameters["database"] != str(root / "storage/rank-paper.db")
        or registry.control(ACCOUNT)["state"] != "paused"
    ):
        raise ValueError(f"模拟清单或初始状态不符 {ACCOUNT} {digest}")
    receipt = {}
    original = None
    activated = False
    try:
        cli(
            "deployment", "set-state", ACCOUNT, "active", "--reason", "隔离模拟账户验收"
        )
        activated = True
        yield receipt
    except BaseException as error:
        original = error
        if not activated:
            try:
                state = checked_registry(root, digest).control(ACCOUNT)["state"]
                error.add_note(f"激活后登记状态 {state}")
                activated = state != "paused"
            except BaseException as read_error:
                error.add_note(f"激活状态未核实 {read_error}")
                activated = True
        raise
    finally:
        if activated:
            try:
                receipt.update(finish_paper(root, digest))
            except BaseException as error:
                if original is None:
                    raise
                original.add_note(f"模拟退出未完成 {error}")
            else:
                if original is not None:
                    original.add_note(f"模拟退出核对 {receipt}")


def register_paper(root, parameters, source_experiment, data):
    """从固定数据版本登记本例独享的本地模拟账户，初始暂停。"""
    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.assets.index import DataIndex

    frame = read_feed_frame(
        DataIndex(get_settings()),
        data["feed_id"],
        data["revision"],
        symbols=data["symbols"],
        start=data["start"],
        end_exclusive=data["end_exclusive"],
    )
    account = ACCOUNT
    broker_account = account + "-" + hashlib.sha256(str(root).encode()).hexdigest()[:12]
    path = root / MANIFEST
    symbols = sorted(frame.symbol.unique())
    parameters = {**parameters, "factor_values_refs": {}}
    manifest = dict(
        deployment_id=account,
        release_id="rank-v1",
        fixed_replay_run_id=source_experiment["run"],
        strategy_id="example_factor_rank",
        strategy_parameters=parameters,
        symbols=symbols,
        account_digest=hashlib.sha256(broker_account.encode()).hexdigest()[:20],
        broker=dict(
            kind="paper_sim",
            parameters=dict(
                database="../../storage/rank-paper.db",
                account_id=broker_account,
                initial_cash="10000",
                symbols={
                    s: dict(
                        symbol=s,
                        contract_size="1",
                        volume_min="1",
                        volume_step="1",
                        price_tick="0.01",
                        currency="USD",
                    )
                    for s in symbols
                },
            ),
        ),
        risk_limits=dict(
            max_order_notional=10000,
            max_quote_age_seconds=300,
            max_daily_loss_fraction=0.9,
            max_drawdown_fraction=0.9,
        ),
        observation_only=False,
        execution_policy=dict(allow_order_submission=True),
    )
    write_yaml(path, manifest)
    cli(
        "deployment",
        "register-manifest",
        path,
        "--name",
        "双因子本地模拟",
        "--source-experiment-id",
        source_experiment["experiment"],
        "--cash-flow-coverage",
        "verified_no_external_flows",
    )
    return frame, manifest["account_digest"]


def simulate(root, frame, digest, data):
    """分段运行并重放上一事件，任一批次前发现停单都拒绝发送。"""
    path = root / MANIFEST
    release = root / "storage/release"
    receipt = cli("deployment", "prepare-release", path, release)
    cli("deployment", "account-owner", path, "claim", "--confirm")
    events = []
    for i, (at, group) in enumerate(frame.groupby("timestamp", sort=True)):
        observed = datetime.now(UTC)
        quotes = [
            dict(
                symbol=r.symbol,
                bid=r.close,
                ask=r.close,
                observed_at=observed.isoformat(),
            )
            for r in group.itertuples()
        ]
        bars = {
            r.symbol: dict(
                open=r.open, high=r.high, low=r.low, close=r.close, volume=r.volume
            )
            for r in group.itertuples()
        }
        events.append(
            json.dumps(
                dict(
                    event_id=str(i),
                    quotes=quotes,
                    decision=dict(
                        signal_at=(at + pd.Timedelta(seconds=1)).isoformat(),
                        available_at=at.isoformat(),
                        input_version=data["feed_id"] + "@" + data["revision"],
                        features=dict(bars=bars),
                    ),
                )
            )
        )
    split = len(events) // 2
    for batch in (events[:split], events[split - 1 :]):
        registry = checked_registry(root, digest)
        if deployment_kill_switch(registry.settings, ACCOUNT).status().state != "armed":
            raise RuntimeError(f"模拟账户已停单，停止输入 {ACCOUNT} {digest}")
        cli(
            "deployment",
            "run-release",
            release,
            receipt["sha256"],
            "--confirm",
            stream="\n".join(batch) + "\n",
            structured=False,
        )
    broker = load_deployment_manifest(path).create_broker(get_settings())
    broker.connect()
    try:
        snapshot = broker.account_snapshot()
        if broker.positions():
            raise ValueError("本地模拟终期未结清")
        return dict(
            deployment=ACCOUNT,
            release=receipt["sha256"],
            equity=str(snapshot.equity),
            database=str(root / "storage/rank-paper.db"),
        )
    finally:
        broker.disconnect()


def main():
    """构建独立工作区并校验引用与重算实际决策和成交完全一致。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()
    require_optional(
        "vnpy,research", "vnpy", "vnpy_portfoliostrategy", "polars", "alphalens"
    )
    root = args.workspace.resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError("演示要求空工作区")
    cli("init", "--dir", root)
    os.environ.update(
        QRS_WORKSPACE=str(root),
        QRS_STORAGE_ROOT=str(root / "storage"),
        QRS_RUNTIME_ROOT=str(root / ".runtime"),
    )
    source = root / "strategies/rank.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("strategy.py"), source)
    descriptor = read_json(root / "qrs-workspace.json")
    descriptor["entries"].setdefault("strategy", {})["example_factor_rank"] = dict(
        source="strategies/rank.py", factory="register"
    )
    write_json(root / "qrs-workspace.json", descriptor)
    cli("workspace", "register", "strategy", "example_factor_rank")
    frame, data = inputs(root, args.synthetic)
    parameters = MultiFactorRankParameters(
        capital=10000,
        gross_exposure=0.5,
        momentum_window=3,
        trend_window=3,
        volatility_window=3,
        include_trend=False,
        rebalance_interval=3,
        first_offset=2,  # 保持样例在第 6、9、12… 个交易日收盘决策。
        top_fraction=0.34,
        exit_date=sorted(
            frame.timestamp.dt.tz_convert("America/New_York")
            .dt.strftime("%Y-%m-%d")
            .unique()
        )[-2],
        price_add=10,
    ).model_dump(mode="json")
    specification = MultiFactorRankStrategy.factor_research_parameters(parameters, 3)
    base = dict(
        name="双因子工程样例",
        hypothesis="核对动量低波动的同源计算与双端交易",
        description="无分红拆股的固定公开窗口，筛选区间用于探索对照；不证明独立样本外有效性。",
        data=data,
    )
    study, study_run = experiment(
        root, "study", {**base, "mode": "research", "factor_research": specification}
    )
    base["description"] += (
        f" 来源研究 {study}，Run {study_run}。"
        f"已查看样本截止 {data['end_exclusive']}；经典配方固定，样本区间重叠。"
    )
    refs = {
        key: cli(
            "data",
            "publish-factor-values",
            study_run,
            key,
            "example-" + key.replace("_", "-"),
        )
        for key in ("momentum", "low_volatility")
    }
    refs["multi_factor_score"] = cli(
        "data",
        "publish-factor-values",
        study_run,
        "multi_factor_score",
        "example-combined",
        "--stage",
        "combined",
    )
    runs = []
    registry = Registry(get_settings())
    for mode, references in (("computed", {}), ("published", refs)):
        config = {
            **base,
            "mode": "backtest",
            "strategy_id": "example_factor_rank",
            "engine": "vnpy",
            "strategy_parameters": {
                k: v
                for k, v in {**parameters, "factor_values_refs": references}.items()
                if k not in {"capital", "gross_exposure"}
            },
            "portfolio": dict(capital=10000, gross_exposure=0.5),
            "cost": dict(commission_rate=0, slippage=0),
            "execution": dict(contract_size=1, price_tick=0.01),
        }
        identity, run_id = experiment(root, mode, config)
        runs.append(
            dict(
                experiment=identity, run=run_id, path=str(registry.get_run_path(run_id))
            )
        )
    for table in ("optimizer_diagnostics", "trades", "weights", "positions", "equity"):
        frames = [pd.read_parquet(Path(r["path"]) / (table + ".parquet")) for r in runs]
        if table == "optimizer_diagnostics":
            for result_frame, mode in zip(
                frames, ("frozen_raw", "published_combined"), strict=True
            ):
                assert set(result_frame.pop("input_mode")) == {mode}
        pd.testing.assert_frame_equal(*frames, check_exact=True)
    result = dict(
        research=dict(experiment=study, run=study_run),
        refs=refs,
        backtests=runs,
        source_bars=int(frame.timestamp.nunique()),
        sample_scope="public fixed scope; no corporate actions; exploration overlap"
        if not args.synthetic
        else "synthetic US calendar; zero corporate actions; exploration",
    )
    from verify import verify

    replay, digest = register_paper(root, parameters, runs[0], data)
    with active_paper(root, digest) as cleanup:
        result["paper"] = simulate(root, replay, digest, data)
        result["verification"] = verify(root, result)
        if result["verification"]["status"] != "verified":
            raise ValueError(f"模拟验账未通过 {ACCOUNT} {digest}")
    result["cleanup"] = cleanup
    write_json(root / "result.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def interrupt(signum, frame):
    """将可捕获的终止信号交给与键盘中断相同的退出路径。"""
    raise KeyboardInterrupt(f"收到信号 {signum}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    main()
