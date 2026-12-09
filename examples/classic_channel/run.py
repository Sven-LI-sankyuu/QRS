"""用同一组公开合成收盘价核对因子研究、历史回放和本地模拟账户。"""

import argparse
import hashlib
import inspect
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
from qrs.brokers.contracts import BrokerQuote, BrokerSymbolSpec
from qrs.config import get_settings
from qrs.data.assets.feeds import get_feed
from qrs.data.pipelines.daily_collection import collect_daily
from qrs.experiment.artifacts.external_registration import register_external_experiment
from qrs.experiment.backtest.engines.qrs_parity.core_session import core_replay_session
from qrs.experiment.backtest.engines.qrs_parity.parity_bundle import write_parity_bundle
from qrs.experiment.backtest.engines.qrs_parity.parity_runner import (
    ParityBacktestRunner,
    ReplayEvent,
)
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import register_experiment
from qrs.experiment.runs.service import execute_experiment
from qrs.io import write_json, write_yaml
from qrs.strategy.implementations.donchian_breakout import DonchianBreakoutStrategy

PARAMETERS = dict(
    entry_window=2, exit_window=2, capital=1000.0, gross_exposure=0.5, price_add=0.0
)
SPEC = BrokerSymbolSpec(
    symbol="TEST",
    contract_size=1,
    volume_min=1,
    volume_step=1,
    price_tick="0.01",
    currency="USD",
)
FEED = "classic.us_equity.1d.adj"


def cli(*arguments, stream=None):
    """用当前解释器的已安装命令执行，失败显示完整诊断。"""
    result = subprocess.run(
        [sys.executable, "-m", "qrs.cli.app", *map(str, arguments)],
        input=stream,
        text=True,
        stdout=subprocess.PIPE,
        check=True,
    )
    return result.stdout


def research(root, settings, prices):
    """发布合成复权日线，冻结无策略身份的两项因子研究，验证首个突破日。"""
    definition = get_feed("yahoo.us_equity.1d.adj").model_copy(
        update={
            "feed_id": FEED,
            "provider": "synthetic",
            "name": "通道案例合成收盘价",
            "update_mode": "manual",
            "schedule": "manual",
        }
    )
    path = root / "feed.json"
    write_json(path, definition.model_dump(mode="json"))
    cli("data", "register-feed", path)
    left, right = prices.index[0].date(), prices.index[-1].date() + timedelta(days=1)
    digest = hashlib.sha256(
        Path(__file__).with_name("prices.csv").read_bytes()
    ).hexdigest()

    def fetch(symbol, start, end):
        """合成数据假定无分红拆股，所有价格和公司行动字段均显式给出。"""
        value = prices.loc[
            (prices.index.date >= start) & (prices.index.date < end), symbol
        ]
        stamps = value.index.tz_localize("America/New_York") + pd.Timedelta(hours=16)
        frame = pd.DataFrame(
            {
                "symbol": symbol,
                "timestamp": stamps,
                "available_at": stamps,
                "volume": 10000.0,
                "dividends": 0.0,
                "split_numerator": 1.0,
                "split_denominator": 1.0,
            }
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
            frame[field] = value.to_numpy(dtype=float)
        return frame, {"source": "public_synthetic_csv", "sha256": digest}

    saved = collect_daily(
        settings, FEED, list(prices), left, right, fetch, eligibility="research"
    )

    def offline(*args):
        """已发布版本必须完全复用，有上游请求即终止。"""
        raise AssertionError("离线复现产生了上游请求")

    reused = collect_daily(
        settings, FEED, list(prices), left, right, offline, eligibility="research"
    )
    assert reused["revision"] == saved["revision"] and not reused["requests"]
    config = root / "factor-study.yaml"
    write_yaml(
        config,
        dict(
            name="两日动量与首次通道突破",
            hypothesis="两日收益刻画价格状态，首次突破只在跨越此前高点的首日报告事件。",
            description="在固定的三资产合成收盘序列上检查两日收益率与首次突破；比较下一日收盘建仓后的一日收益和两组截面评价。固定价格样本用于核对计算，不估计真实预测收益。",
            mode="research",
            data=dict(
                feed_id=FEED,
                revision=saved["revision"],
                symbols=list(prices),
                start=str(left),
                end_exclusive=str(right),
            ),
            factor_research=dict(
                factors=[
                    dict(factor_key=key, factor_id=identity, parameters={"lookback": 2})
                    for key, identity in [
                        ("momentum", "price_momentum"),
                        ("breakout", "first_breakout"),
                    ]
                ],
                evaluation=dict(
                    horizons=[1], quantiles=2, min_assets=2, min_valid_periods=2
                ),
            ),
        ),
    )
    registry = Registry(settings)
    contract = register_experiment(settings, registry, config)
    (run,) = execute_experiment(settings, registry, contract.experiment_id)
    if run.status.value != "completed":
        raise RuntimeError(run.error)
    rows = pd.read_parquet(
        registry.get_run_path(run.run_id) / "factor_observations.parquet"
    )
    chosen = rows[rows.instrument_id.str.contains("TEST")]
    day = chosen[pd.to_datetime(chosen.date).dt.strftime("%Y-%m-%d").eq("2024-01-05")]
    assert abs(day.loc[day.factor_key.eq("momentum"), "value"].item() - 0.2) < 1e-12
    event = day.loc[day.factor_key.eq("breakout")].iloc[0]
    assert event.value == 1 and event.event_id
    assert (
        chosen.loc[chosen.factor_key.eq("breakout"), "status"] == "confirmed_no_event"
    ).any()
    return dict(
        feed_revision=saved["revision"],
        experiment=contract.experiment_id,
        run=run.run_id,
        momentum=0.2,
        breakout_event=event.event_id,
    )


def events(prices, origin=None):
    """历史用真实收盘日期，模拟端压缩时钟，两端看到同样的行情、决策和下一笔成交价。"""
    for i, (day, price) in enumerate(prices.TEST.items()):
        at = (
            origin + timedelta(milliseconds=20 * i)
            if origin
            else (day.tz_localize("America/New_York") + pd.Timedelta(hours=16))
            .to_pydatetime()
            .astimezone(UTC)
        )
        active = at + timedelta(milliseconds=1)
        timing = dict(
            calendar="XNYS",
            signal_at=at.isoformat(),
            quote_visible_until=at.isoformat(),
            effective_at=active.isoformat(),
            expires_at=(at + timedelta(seconds=100)).isoformat(),
        )
        features = dict(
            timing=timing,
            sizing_basis="initial_capital",
            bars={"TEST": dict(high=price, low=price, close=price)},
        )
        quote = BrokerQuote(symbol="TEST", bid=price, ask=price, observed_at=at)
        yield ReplayEvent(
            at,
            (quote,),
            input_version=day.date().isoformat(),
            available_at=at,
            features=features,
            decision_id=str(i),
        )
        yield ReplayEvent(
            active,
            (quote.model_copy(update={"observed_at": active}),),
            session_date=day.date().isoformat(),
        )


def backtest(root, settings, prices, revision):
    """先冻结指定引擎和模型的实验，再回放行情，逐日验账后入库。"""
    stream = list(events(prices))
    at = stream[0].at
    runtime = core_replay_session(
        DonchianBreakoutStrategy(**PARAMETERS),
        native_run_id="classic-channel-history",
        strategy_id="donchian_breakout",
        at=at,
        symbols={"TEST": SPEC},
        capital=1000,
        directory=root / "historical-account",
    )
    plan = dict(
        schema_version="1.1",
        name="两日 Donchian 通道",
        hypothesis="合成样本首次突破时持有半仓，向下突破时平仓。",
        description="同一计算核心与公开的合成日线分别进入历史引擎和模拟账户，核对下一报价成交、整股数量和现金。",
        engine_id="qrs_parity",
        strategy_id="donchian_breakout",
        parameters=PARAMETERS,
        market="us_equity",
        symbols=["TEST"],
        timeframe="1d",
        requested_start=at.isoformat(),
        requested_end=(stream[-1].at + timedelta(seconds=1)).isoformat(),
        time_basis="utc",
        initial_capital="1000",
        currency="USD",
        currency_decimals=8,
        cost_model=dict(
            execution_model="frozen_event_limit", costs="zero_commission_zero_slippage"
        ),
        model_sha256=hashlib.sha256(
            inspect.getsource(DonchianBreakoutStrategy).encode()
        ).hexdigest(),
        dataset_id=FEED + "@" + revision,
        performance=dict(periods_per_year=252, annual_risk_free_rate=0),
    )
    registered = register_external_experiment(settings, Registry(settings), plan)
    runner = ParityBacktestRunner(runtime)
    result = runner.run(stream, output=root / "history")
    identity = {
        **plan,
        "native_run_id": "classic-channel-history",
        "native_metrics": {},
    }
    verified = write_parity_bundle(
        result,
        identity=identity,
        specs=runtime.session.broker.symbols,
        output=root / "bundle",
        expected_sessions=[day.date().isoformat() for day in prices.index],
    )
    assert (
        verified.daily_equity is not None
        and float(result["daily"][-1]["equity"]) == 836
    )
    run = runner.publish(
        root / "bundle", settings=settings, experiment_id=registered["experiment_id"]
    )
    return dict(experiment=registered["experiment_id"], run=run["run_id"], equity=836)


def simulate(root, settings, prices):
    """冻结本地模拟发布、核对成交与停单锁，并创建独立的只读观察任务。"""
    from qrs.deployment.definition.manifest import load_deployment_manifest

    account = "classic-channel-paper"
    account_hash = hashlib.sha256(account.encode()).hexdigest()[:20]
    manifest = dict(
        deployment_id=account,
        release_id="classic-v1",
        strategy_id="donchian_breakout",
        strategy_parameters=PARAMETERS,
        symbols=["TEST"],
        account_digest=account_hash,
        broker=dict(
            kind="paper_sim",
            parameters=dict(
                database=str(root / "paper.db"),
                account_id=account,
                initial_cash="1000",
                symbols={"TEST": SPEC.model_dump(mode="json")},
            ),
        ),
        risk_limits=dict(
            max_order_notional=1000,
            max_quote_age_seconds=300,
            max_daily_loss_fraction=0.9,
            max_drawdown_fraction=0.9,
        ),
        observation_only=False,
        execution_policy=dict(allow_order_submission=True),
    )
    path = root / "paper.yaml"
    write_yaml(path, manifest)
    cli("deployment", "register-manifest", path, "--name", "经典通道模拟")
    cli("deployment", "set-state", account, "active", "--reason", "合成账户验收")
    release = root / "release"
    receipt = json.loads(cli("deployment", "prepare-release", path, release))
    origin = datetime.now(UTC) - timedelta(seconds=1)
    feed = []
    for i, e in enumerate(events(prices, origin)):
        item = dict(
            event_id=str(i), quotes=[q.model_dump(mode="json") for q in e.quotes]
        )
        if e.decision_id is not None:
            item["decision"] = dict(
                signal_at=e.at.isoformat(),
                available_at=e.at.isoformat(),
                input_version=e.input_version,
                features=e.features,
            )
        feed.append(json.dumps(item))
    cli(
        "deployment",
        "run-release",
        release,
        receipt["sha256"],
        "--confirm",
        stream="\n".join(feed) + "\n",
    )
    stopped = json.loads(cli("deployment", "halt", account, "--reason", "模拟账户核对"))
    resumed = json.loads(cli("deployment", "resume", account, "--confirm"))
    assert stopped["state"] == "halted" and resumed["state"] == "armed"
    raw = {
        **manifest,
        "deployment_id": "classic-channel-observation",
        "account_digest": hashlib.sha256(b"classic-observation").hexdigest()[:20],
        "broker": {
            "kind": "paper_sim",
            "parameters": {
                **manifest["broker"]["parameters"],
                "account_id": "classic-observation",
                "database": str(root / "observer.db"),
            },
        },
        "observation_only": True,
        "execution_policy": {"allow_order_submission": False},
    }
    for key in ("strategy_id", "strategy_parameters"):
        del raw[key]
    observer = root / "observation.yaml"
    write_yaml(observer, raw)
    cli("deployment", "register-manifest", observer, "--name", "经典通道账户观察")
    cli("deployment", "observe-broker", observer, "--once")
    broker = load_deployment_manifest(path).create_broker(settings)
    broker.connect()
    try:
        fills = [
            r
            for r in broker.fetch_statement_entries(origin, datetime.now(UTC))
            if r.kind == "fill"
        ]
        snapshot = broker.account_snapshot()
        assert (
            len(fills) == 2
            and snapshot.cash == 836
            and snapshot.equity == 836
            and not broker.positions()
        )
        return dict(
            deployment=account,
            observation=raw["deployment_id"],
            release=receipt["sha256"],
            fills=[r.model_dump(mode="json") for r in fills],
            equity=836,
        )
    finally:
        broker.disconnect()


def main():
    """在全新工作区运行，完成后输出网页可查询的实验、执行和部署身份。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    root = parser.parse_args().workspace.resolve()
    root.mkdir(parents=True, exist_ok=False)
    os.environ.update(
        QRS_WORKSPACE=str(root),
        QRS_STORAGE_ROOT=str(root / "storage"),
        QRS_RUNTIME_ROOT=str(root / ".runtime"),
    )
    settings = get_settings()
    prices = pd.read_csv(
        Path(__file__).with_name("prices.csv"), index_col="date", parse_dates=True
    )
    factors = research(root, settings, prices)
    result = dict(
        factors=factors,
        backtest=backtest(root, settings, prices, factors["feed_revision"]),
        paper=simulate(root, settings, prices),
    )
    write_json(root / "result.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
