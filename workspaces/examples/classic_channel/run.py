"""用同一组公开合成收盘价核对因子研究、历史回放和本地模拟账户。"""

import argparse
import getpass
import hashlib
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
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import register_experiment
from qrs.experiment.runs.service import execute_experiment
from qrs.io import read_yaml, write_json, write_yaml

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
    path = root / "data_sources/classic-feed.json"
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
    config = root / "experiments/factor-study.yaml"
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
                        ("momentum", "example_momentum"),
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


def backtest(root, settings, prices, revision):
    """冻结合成数据与原生策略模板，用逐笔成交和日终现金核对历史端。"""
    config = root / "experiments/channel-backtest.yaml"
    write_yaml(
        config,
        dict(
            name="两日通道原生组合",
            hypothesis="首次上破买入半仓，下破退出",
            description="使用公开十个交易日的合成价格，核验通道窗口、整股限价单和下一日撮合。账户以美元计价，忽略手续费和滑点，仅用于检查两端的订单、成交与现金。",
            strategy_id="example_channel",
            mode="backtest",
            engine="vnpy",
            strategy_parameters={
                k: v
                for k, v in PARAMETERS.items()
                if k not in {"capital", "gross_exposure"}
            },
            data=dict(
                feed_id=FEED,
                revision=revision,
                symbols=["TEST"],
                start=str(prices.index[0].date()),
                end_exclusive=str(prices.index[-1].date() + timedelta(days=1)),
            ),
            portfolio=dict(capital=1000, gross_exposure=0.5),
            cost=dict(commission_rate=0, slippage=0),
            execution=dict(contract_size=1, price_tick=0.01),
        ),
    )
    registry = Registry(settings)
    contract = register_experiment(settings, registry, config)
    (run,) = execute_experiment(settings, registry, contract.experiment_id)
    if run.status.value != "completed":
        raise RuntimeError(run.error)
    directory = registry.get_run_path(run.run_id)
    trades = pd.read_parquet(directory / "trades.parquet")
    equity = pd.read_parquet(directory / "equity.parquet")
    assert list(zip(trades.price, trades.volume, strict=True)) == [(12, 41), (8, 41)]
    assert equity.iloc[-1]["cash"] == 836
    return dict(experiment=contract.experiment_id, run=run.run_id, equity=836)


def simulate(root, settings, prices):
    """冻结本地模拟发布、核对成交与停单锁，并创建独立的只读观察任务。"""
    from qrs.deployment.controls.kill_switch import deployment_kill_switch
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.definition.manifest import load_deployment_manifest
    from qrs.deployment.query.trading_status import TradingStatusQuery

    path = root / "deployments/channel_paper/deployment.yaml"
    config = load_deployment_manifest(path)
    if (
        config.environment != "paper"
        or config.broker.kind != "paper_sim"
        or config.broker.parameters["database"]
        != str(root / "storage/classic-channel/paper.db")
        or settings.storage_root != root / "storage"
        or settings.workspace_root != root
    ):
        raise ValueError("案例只允许使用本工作区的独立合成账户")
    manifest = read_yaml(path)
    account = config.deployment_id
    registry = Deployments(settings)
    cli("deployment", "register-manifest", path, "--name", "经典通道模拟")
    if (
        registry.get(account).account_digest != config.account_digest
        or registry.control(account)["state"] != "paused"
    ):
        raise ValueError("新合成账户身份或初始状态不符")
    release = root / "storage/classic-channel/release"
    receipt = json.loads(cli("deployment", "prepare-release", path, release))
    cli("deployment", "account-owner", path, "claim", "--confirm")
    origin = datetime.now(UTC) - timedelta(seconds=1)
    feed = []
    for i, (day, price) in enumerate(prices.TEST.items()):
        at = origin + timedelta(milliseconds=20 * i)
        bar = dict(open=price, high=price, low=price, close=price, volume=10000)
        quote = BrokerQuote(symbol="TEST", bid=price, ask=price, observed_at=at)
        feed.append(
            json.dumps(
                dict(
                    event_id=str(i),
                    quotes=[quote.model_dump(mode="json")],
                    decision=dict(
                        signal_at=at.isoformat(),
                        available_at=at.isoformat(),
                        input_version=day.date().isoformat(),
                        features={"bars": {"TEST": bar}},
                    ),
                )
            )
        )
    # 在持仓中间以同一冻结发布重新启用，再送一次上一事件以检查去重。
    split = len(feed) // 2
    switch = deployment_kill_switch(settings, account)
    try:
        registry.transition(account, "active", "合成账户验收")
        for batch in (feed[:split], feed[split - 1 :]):
            cli(
                "deployment",
                "run-release",
                release,
                receipt["sha256"],
                "--confirm",
                stream="\n".join(batch) + "\n",
            )
        stopped = json.loads(
            cli("deployment", "halt", account, "--reason", "模拟账户核对")
        )
        resumed = json.loads(cli("deployment", "resume", account, "--confirm"))
        assert stopped["state"] == "halted" and resumed["state"] == "armed"
    finally:
        # 有限回放结束后没有持续观察进程，停单和暂停都要落到原账户。
        try:
            switch.halt("通道案例结束", operator=getpass.getuser())
        finally:
            registry.transition(account, "paused", "通道案例结束")
    state = TradingStatusQuery(settings).status(account)
    gate = switch.status().state
    if (
        gate != "halted"
        or state["lifecycle"] != "paused"
        or state["health"]["active_issues"]
    ):
        raise RuntimeError("合成账户结束状态或观察异常，请检查本次回放")
    raw = {
        **manifest,
        "deployment_id": "classic-channel-observation",
        "account_digest": hashlib.sha256(b"classic-observation").hexdigest()[:20],
        "broker": {
            "kind": "paper_sim",
            "parameters": {
                **manifest["broker"]["parameters"],
                "account_id": "classic-observation",
                "database": "../../storage/classic-channel/observer.db",
            },
        },
        "observation_only": True,
        "execution_policy": {"allow_order_submission": False},
    }
    for key in ("strategy_id", "strategy_parameters"):
        del raw[key]
    observer = root / "deployments/channel_observation/deployment.yaml"
    write_yaml(observer, raw)
    cli("deployment", "register-manifest", observer, "--name", "经典通道账户观察")
    cli("deployment", "observe-broker", observer, "--once")
    broker = config.create_broker(settings)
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
            and not broker.open_orders()
            and not broker.positions()
        )
        return dict(
            deployment=account,
            lifecycle=state["lifecycle"],
            switch=gate,
            observation=raw["deployment_id"],
            release=receipt["sha256"],
            fills=[r.model_dump(mode="json") for r in fills],
            equity=836,
        )
    finally:
        broker.disconnect()


def publish_definitions(root, settings):
    """只公开两项示例定义，公开研究计数与本次选入的实验集合一致。"""
    from qrs.api.queries import QueryService
    from qrs.factor.query.models import FactorSummary
    from qrs.strategy.query.models import StrategySummary

    query = QueryService(settings, Registry(settings))
    strategy = query.strategy("example_channel")
    factor = query.factor("example_momentum")
    strategy.update(
        experiments=[],
        deployments=[],
        experiment_count=0,
        completed_run_count=0,
        failed_run_count=0,
        last_experiment_at=None,
    )
    factor.update(
        experiments=[],
        research=[],
        research_count=0,
        completed_run_count=0,
        failed_run_count=0,
        latest_research_at=None,
        module_path="",
        source_metadata={},
    )
    view = {
        "strategies": {
            "example_channel": {
                "summary": StrategySummary.model_validate(
                    {k: strategy[k] for k in StrategySummary.model_fields}
                ).model_dump(mode="json"),
                "detail": strategy,
            }
        },
        "factors": {
            "example_momentum": {
                "summary": FactorSummary.model_validate(
                    {k: factor[k] for k in FactorSummary.model_fields}
                ).model_dump(mode="json"),
                "detail": factor,
            }
        },
    }
    path = root / "configs/public-objects.json"
    write_json(path, view)
    cli("workspace", "publish-view", path)


def configure_notification_preview(root, settings):
    """为公开合成案例配置隔离发件箱，禁止装配真实渠道凭据。"""
    from qrs.deployment.observation.notification_activation import activation_boundary

    write_yaml(
        root / "configs/notifications/settings.yaml",
        {
            "enabled": True,
            "site_url": None,
            "display_timezone": "UTC",
        },
    )
    write_yaml(
        root / "configs/notifications/channels.yaml",
        {
            "channels": [
                {
                    "channel_id": "example-preview",
                    "adapter": "webhook",
                    "webhook_env": "QRS_EXAMPLE_PREVIEW_ENDPOINT",
                    "minimum_send_interval": 0,
                }
            ]
        },
    )
    write_yaml(
        root / "configs/notifications/routes.yaml",
        {
            "routes": [
                {
                    "channel_ids": ["example-preview"],
                }
            ]
        },
    )
    activation_boundary(settings, datetime.now(UTC), True)


def notification_preview(root, settings):
    """消费实际原生模拟成交并离线渲染，发件箱保持待发且不进行网络发送。"""
    from contextlib import closing

    from qrs.deployment.observation.notification_events import DeploymentEventProducer
    from qrs.notifications.adapters.feishu import render_pages
    from qrs.notifications.store import NotificationStore, event_from_row

    result = DeploymentEventProducer(settings).tick_all()
    if result["state"] != "healthy":
        raise RuntimeError(result)
    store = NotificationStore(settings.storage_root / "notifications.db")
    with closing(store.connect(readonly=True)) as db:
        events = [
            event_from_row(dict(row))
            for row in db.execute(
                "SELECT * FROM events WHERE category='order' ORDER BY created_at"
            )
        ]
        pending = db.execute(
            "SELECT COUNT(*) FROM deliveries WHERE state='pending'"
        ).fetchone()[0]
    if len(events) != 2 or pending < 2:
        raise ValueError("公开模拟的两笔实际成交未完整进入隔离发件箱")
    directory = root / "storage/classic-channel/notification-preview"
    for event in events:
        write_json(
            directory / (event.event_id + ".json"),
            {
                "event": event.model_dump(mode="json"),
                "pages": render_pages(event),
            },
        )
    return dict(
        actual_fills=len(events),
        queued=pending,
        external_sends=0,
        preview=str(directory),
    )


def main():
    """在全新工作区运行，完成后输出网页可查询的实验、执行和部署身份。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument(
        "--research-only", action="store_true", help="只在新空目录做因子和回测"
    )
    parser.add_argument("--publish-view", action="store_true", help="公开两项示例定义")
    parser.add_argument(
        "--notification-preview",
        action="store_true",
        help="消费原生模拟成交并离线预览通知，不发送网络消息",
    )
    args = parser.parse_args()
    root = args.workspace.resolve()
    from qrs.workspace import initialize_workspace

    if args.research_only and (args.publish_view or args.notification_preview):
        parser.error("研究模式不发布展示或预览通知")
    if args.research_only or not (root / "qrs-workspace.json").is_file():
        initialize_workspace(root, with_examples=True)
    if (root / "storage/classic-channel").exists():
        raise FileExistsError("此工作区已有通道案例结果")
    os.environ.update(
        QRS_WORKSPACE=str(root),
        QRS_STORAGE_ROOT=str(root / "storage"),
        QRS_RUNTIME_ROOT=str(root / ".runtime"),
    )
    settings = get_settings()
    if args.notification_preview:
        configure_notification_preview(root, settings)
    cli("workspace", "register", "factor", "example_momentum")
    cli("workspace", "register", "strategy", "example_channel")
    products = root / "storage/classic-channel"
    products.mkdir(parents=True)
    prices = pd.read_csv(
        Path(__file__).with_name("prices.csv"), index_col="date", parse_dates=True
    )
    factors = research(root, settings, prices)
    result = dict(
        factors=factors,
        backtest=backtest(root, settings, prices, factors["feed_revision"]),
    )
    if not args.research_only:
        result["paper"] = simulate(root, settings, prices)
    if args.notification_preview:
        result["notifications"] = notification_preview(root, settings)
    if args.publish_view:
        publish_definitions(root, settings)
    write_json(root / "storage/classic-channel/result.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
