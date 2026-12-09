"""离线案例二／三的正式研究编排：先冻结计划，再读取PIT、滚动预测和账户回放。

所有标的、财报和行情来自正式发布的合成DataFeed。模型属于各实验的Run，
预测复用派生Factor发布；账户成交、公司行动和日终通过独立规范包验账。
"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import exchange_calendars as xcals
import pandas as pd

from qrs.brokers.contracts import BrokerQuote, BrokerSymbolSpec
from qrs.data.assets.contracts import DatasetRef
from qrs.data.assets.demo.demo_fixture import seed_demo
from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest
from qrs.experiment.artifacts.external_registration import register_external_experiment
from qrs.experiment.artifacts.factor_values import publish_factor_values
from qrs.experiment.backtest.engines.qrs_parity.core_session import core_replay_session
from qrs.experiment.backtest.engines.qrs_parity.parity_bundle import write_parity_bundle
from qrs.experiment.backtest.engines.qrs_parity.parity_runner import (
    ParityBacktestRunner,
    ReplayEvent,
)
from qrs.experiment.definition.index import Registry
from qrs.experiment.query.experiment_query import ExperimentQuery
from qrs.experiment.research.forecasting import (
    LightGBMForecaster,
    RidgeForecaster,
    rolling_forecast,
)
from qrs.io import write_json
from qrs.strategy.definition.core import ExecutionTimingContract
from qrs.strategy.implementations.multifactor_portfolio_core import (
    RegisteredMultiFactorCore,
)

STRATEGY_ID = "multifactor_portfolio_core"


def _panel_request(metadata):
    """所有来源均冻结为精确版本，训练区间和执行区间分别保存。"""
    feeds = metadata["feeds"]
    return PITPanelRequest(
        price_feed="demo.us_equity.1d.raw@" + feeds["demo.us_equity.1d.raw"],
        financial_feed="demo.us_financial_facts@" + feeds["demo.us_financial_facts"],
        industry_feed="demo.us_industry@" + feeds["demo.us_industry"],
        universe=metadata["universe"],
        start="2023-01-03",
        end_exclusive="2024-09-01",
    )


def _training(panel, calendar):
    """按当时财报、行业、价格计算特征；标签明确绑定次交易日开盘至收盘。"""
    prices = panel.prices
    fundamentals = panel.fundamentals()
    joined = prices.join(fundamentals)
    joined["value"] = joined.equity / (joined.shares * joined.close)
    joined["quality"] = joined.net_income / joined.assets
    adjusted = prices.adjclose.unstack("symbol")
    momentum = (
        adjusted.pct_change(20, fill_method=None)
        .stack(future_stack=True)
        .rename("momentum")
    )
    volatility = (
        adjusted.pct_change(fill_method=None)
        .rolling(20)
        .std()
        .stack(future_stack=True)
        .rename("volatility")
    )
    joined = joined.join(momentum).join(volatility)
    features = joined[["value", "quality", "momentum", "volatility"]]

    next_close = prices.close.unstack("symbol").shift(-1)
    next_open = prices.open.unstack("symbol").shift(-1)
    labels = (
        (next_close / next_open - 1).stack(future_stack=True).reindex(features.index)
    )
    valid = features.notna().all(axis=1)
    membership = (
        panel.universe_mask.stack(future_stack=True)
        .reindex(features.index)
        .fillna(False)
    )
    valid &= membership
    features, labels = features.loc[valid], labels.loc[valid]
    samples = pd.DataFrame(index=features.index)
    dates = samples.index.get_level_values("date")
    samples["observation_at"] = [panel.decisions[day] for day in dates]
    samples["feature_available_at"] = samples.observation_at
    samples["instrument_id"] = [
        "us_equity:" + symbol for symbol in samples.index.get_level_values("symbol")
    ]
    samples["label_start"] = [
        calendar.session_open(calendar.next_session(pd.Timestamp(day))) for day in dates
    ]
    samples["label_end"] = [
        calendar.session_close(calendar.next_session(pd.Timestamp(day)))
        for day in dates
    ]
    samples["label_available_at"] = samples.label_end
    unavailable = labels.isna().to_numpy()
    samples.loc[unavailable, ["label_start", "label_end", "label_available_at"]] = (
        pd.NaT
    )
    return (
        features.reset_index(drop=True),
        samples.reset_index(drop=True),
        labels.to_numpy(),
        joined,
    )


def _fundamental_scores(joined, industry, membership):
    """先按日标准化估值与质量，再在当时已知行业内中心化。"""
    result = {}
    for day, group in joined.groupby(level="date"):
        frame = group.droplevel("date")[["value", "quality"]].copy()
        frame = frame.loc[frame.notna().all(axis=1)]
        frame = frame.loc[[s for s in frame.index if membership.loc[day, s]]]
        if frame.empty:
            continue
        scale = frame.std(ddof=0).replace(0, 1)
        standardized = (frame - frame.mean()) / scale
        groups = industry.xs(day).sic.reindex(frame.index)
        if groups.isna().any():
            raise ValueError("中性化缺少当时可知行业")
        centered = standardized - standardized.groupby(groups).transform("mean")
        result[day] = centered.sum(axis=1).to_dict()
    return result


def _events(panel, calendar, dates, scores, digests, retirement):
    """收盘形成目标，下一交易日开盘执行，退市作为独立实际公司行动处理。"""
    prices = panel.prices
    membership = panel.universe_mask
    symbols = panel.symbols
    events = []
    for number, date in enumerate(dates):
        day = date.date().isoformat()
        opened, closed = calendar.session_open(date), calendar.session_close(date)
        rows = prices.xs(day)
        active = rows.index.intersection(symbols)

        def quotes(column, at, rows=rows, active=active):
            """报价逐事件到达，日内开盘事实只参与执行，收盘特征受PIT屏障约束。"""
            return tuple(
                BrokerQuote(
                    symbol=s,
                    bid=Decimal(str(rows.loc[s, column])).quantize(
                        Decimal("0.00000001")
                    ),
                    ask=Decimal(str(rows.loc[s, column])).quantize(
                        Decimal("0.00000001")
                    ),
                    observed_at=at.to_pydatetime(),
                )
                for s in active
            )

        actions = ()
        if day == retirement["delisted_at"]:
            previous = prices.loc[
                (prices.index.get_level_values("date") < day)
                & (
                    prices.index.get_level_values("symbol")
                    == retirement["delisted_symbol"]
                )
            ].iloc[-1]
            actions = (
                dict(
                    event_id="demo-delisting",
                    symbol=retirement["delisted_symbol"],
                    delist_price=str(
                        Decimal(str(previous.close)).quantize(Decimal("0.00000001"))
                        * Decimal(str(1 + retirement["delisting_return"]))
                    ),
                ),
            )
        events.append(
            ReplayEvent(
                opened.to_pydatetime(),
                quotes("open", opened),
                corporate_actions=actions,
            )
        )
        events.append(ReplayEvent(closed.to_pydatetime(), quotes("close", closed)))
        signal = closed + pd.Timedelta(seconds=1)
        features, identity, models = {}, None, ()
        if number < len(dates) - 1:
            following = dates[number + 1]
            timing = ExecutionTimingContract(
                calendar="XNYS",
                signal_at=signal.to_pydatetime(),
                quote_visible_until=signal.to_pydatetime(),
                effective_at=calendar.session_open(following).to_pydatetime(),
                expires_at=calendar.session_close(following).to_pydatetime(),
            )
            features = dict(
                scores={} if number == len(dates) - 2 else scores[day],
                timing=timing.model_dump(mode="json"),
                constructor_inputs={"tradable": membership.loc[day].to_dict()},
            )
            identity, models = "close-" + day, tuple(digests.get(day, ()))
        events.append(
            ReplayEvent(
                signal.to_pydatetime(),
                input_version=hashlib.sha256(
                    json.dumps(panel.lineage(), sort_keys=True).encode()
                ).hexdigest(),
                available_at=signal.to_pydatetime(),
                features=features,
                decision_id=identity,
                session_date=day,
                model_digests=models,
            )
        )
    return events


def run_stage3_cases(settings, *, include_lightgbm=True):
    """先冻结四项实验，再执行滚动预测和PIT组合；全部事实通过现有目录核验。"""
    from qrs.config import settings_scope

    with settings_scope(settings):
        return _run_stage3_cases(settings, include_lightgbm)


def _run_stage3_cases(settings, include_lightgbm):
    """按当前研究工作区发布样本、冻结登记、执行并核对模型工件。"""
    metadata = seed_demo(settings)
    calendar = xcals.get_calendar("XNYS", start="2022-12-20", end="2025-01-10")
    dates = calendar.sessions_in_range("2024-06-17", "2024-07-12")
    request = _panel_request(metadata)
    source = DatasetRef(
        feed_id=request.price_feed.split("@")[0],
        revision=request.price_feed.split("@")[1],
        symbols=metadata["symbols"],
        start=request.start,
        end_exclusive=request.end_exclusive,
        universe_revision=request.universe,
        survivorship_bias="point_in_time",
    )
    package = Path(__file__).parents[2]
    engine_digest = hashlib.sha256(
        b"".join(
            (package / name).read_bytes()
            for name in (
                "experiment/backtest/engines/qrs_parity/parity_runner.py",
                "experiment/backtest/engines/qrs_parity/parity_accounting.py",
                "experiment/backtest/engines/qrs_parity/parity_bundle.py",
                "brokers/adapters/simulated/broker.py",
                "brokers/adapters/simulated/accounting.py",
                "strategy/runtime/driver.py",
                "brokers/risk/limits.py",
                "brokers/orders/session.py",
                "experiment/backtest/engines/qrs_parity/core_session.py",
                "strategy/runtime/intent_translator.py",
                "experiment/artifacts/forecast_artifacts.py",
            )
        )
    ).hexdigest()
    methods = [
        "equal",
        "ridge",
        *(["lightgbm"] if include_lightgbm else []),
        "fundamental",
    ]
    if include_lightgbm:
        LightGBMForecaster()
    registry = Registry(settings)
    source_digest = hashlib.sha256(
        Path(__file__).read_bytes()
        + (package / "strategy/definition/core.py").read_bytes()
        + (
            package / "strategy/implementations/multifactor_portfolio_core.py"
        ).read_bytes()
        + (package / "strategy/composition/cross_sectional.py").read_bytes()
        + (package / "experiment/research/forecasting.py").read_bytes()
    ).hexdigest()
    plans, registrations = {}, {}
    for method in methods:
        plans[method] = dict(
            schema_version="1.1",
            name="stage3-" + method,
            hypothesis="在同一PIT样本和次交易日开盘执行规则下，核对滚动预测与估值质量组合的可复现性及真实持仓退市损失。",
            description="固定种子的合成行情、延迟财报和历史成员；模型只在清洗后的训练子集拟合，验证集选参，下一测试窗推断。收益仅支持本合成样本的工程验收。",
            engine_id="qrs_parity",
            strategy_id=STRATEGY_ID,
            parameters={"k": 12 if method == "fundamental" else 5, "buffer": 1},
            market="us_equity",
            symbols=metadata["symbols"],
            timeframe="1d",
            requested_start=calendar.session_open(dates[0]).isoformat(),
            requested_end=(dates[-1] + pd.Timedelta(days=1))
            .tz_localize("UTC")
            .isoformat(),
            time_basis="utc",
            initial_capital="100000",
            currency="USD",
            currency_decimals=8,
            model_sha256=source_digest,
            dataset_id=request.price_feed,
            performance={"periods_per_year": 252, "annual_risk_free_rate": 0},
            cost_model={
                "execution_model": "next_open_zero_friction",
                "engine_source_sha256": engine_digest,
                "score_method": method,
                "factor_data": source.model_dump(mode="json"),
                "pit_request": request.model_dump(mode="json"),
                "train_sessions": 80,
                "validation_sessions": 20,
                "test_sessions": 20,
                "embargo_sessions": 1,
                "alphas": [0.01, 1],
                "seed": 0,
            },
        )
        registrations[method] = register_external_experiment(
            settings, registry, plans[method]
        )
    panel = PITDataPanel(settings, request)
    features, samples, labels, joined = _training(panel, calendar)
    fundamental = _fundamental_scores(joined, panel.industry, panel.universe_mask)
    results = []
    for method in methods:
        experiment_id = registrations[method]["experiment_id"]
        existing = [
            row
            for row in registry.list_runs(experiment_id)
            if row["status"] == "completed"
        ]
        if existing:
            run_id = existing[0]["run_id"]
            ExperimentQuery(settings, registry).run(run_id)
            reference = None
            if method in {"ridge", "lightgbm"}:
                sources = registry._rows(
                    "SELECT * FROM datasets WHERE source_id='factor_values' "
                    "AND dataset_id=? ORDER BY created_at DESC",
                    ("demo-model-" + method,),
                )
                source = next(
                    (
                        row
                        for row in sources
                        if json.loads(
                            (Path(row["path"]) / "manifest.json").read_text()
                        )["source_run_id"]
                        == run_id
                    ),
                    None,
                )
                reference = (
                    dict(
                        source_id="factor_values",
                        dataset_id=source["dataset_id"],
                        revision=source["revision"],
                        output_key="model_prediction",
                        stage="raw",
                    )
                    if source
                    else publish_factor_values(
                        settings,
                        registry,
                        run_id,
                        "model_prediction",
                        "demo-model-" + method,
                    )
                )
            results.append(
                dict(
                    method=method,
                    experiment_id=experiment_id,
                    run_id=run_id,
                    factor_reference=reference,
                    reused=True,
                )
            )
            continue
        native_id = (
            "stage3-" + method + "-" + experiment_id[-12:] + "-" + uuid4().hex[:6]
        )
        work = settings.storage_root / "demo/stage3" / native_id
        work.mkdir(parents=True, exist_ok=False)
        models, digest_dates, forecast = [], {}, None
        if method in {"ridge", "lightgbm"}:
            rolling = rolling_forecast(
                features,
                samples,
                labels,
                run_directory=work,
                input_version=json.dumps(panel.lineage(), sort_keys=True),
                label_contract={
                    "start": "next_session_open",
                    "end": "next_session_close",
                    "available_at": "next_session_close",
                    "unit": "simple_return",
                },
                train_sessions=80,
                validation_sessions=20,
                test_sessions=20,
                embargo=1,
                alphas=(0.01, 1),
                forecaster=RidgeForecaster if method == "ridge" else LightGBMForecaster,
            )
            forecast = rolling.factors
            selected = forecast.loc[forecast.status.eq("valid")]
            scores = {
                day: dict(
                    zip(
                        group.instrument_id.str.removeprefix("us_equity:"),
                        group.value,
                        strict=True,
                    )
                )
                for day, group in selected.groupby("date")
            }
            digest_dates = {
                day: tuple(group.model_artifact_sha256.unique())
                for day, group in selected.groupby("date")
            }
            models = sorted((work / "model_artifacts").glob("*.json"))
        elif method == "fundamental":
            scores = fundamental
        else:
            scores = {
                day: {
                    s: 1.0
                    for s in metadata["symbols"]
                    if panel.universe_mask.loc[day, s]
                }
                for day in panel.decisions
            }
        needed = [date.date().isoformat() for date in dates[:-2]]
        if set(needed) - set(scores):
            raise ValueError("滚动预测未覆盖正式执行区间")
        specs = {
            s: BrokerSymbolSpec(
                symbol=s,
                contract_size=1,
                volume_min="0.000001",
                volume_step="0.000001",
                price_tick="0.00000001",
                currency="USD",
            )
            for s in metadata["symbols"]
        }
        runtime = core_replay_session(
            RegisteredMultiFactorCore(**plans[method]["parameters"]),
            native_run_id=native_id,
            strategy_id=STRATEGY_ID,
            at=calendar.session_open(dates[0]).to_pydatetime(),
            symbols=specs,
            capital=100000,
            directory=work / "account",
        )
        native = ParityBacktestRunner(runtime).run(
            _events(panel, calendar, dates, scores, digest_dates, metadata),
            output=work / "native",
        )
        bundle = work / "bundle"
        write_parity_bundle(
            native,
            identity=dict(plans[method], native_run_id=native_id),
            specs=specs,
            output=bundle,
            expected_sessions=[date.date().isoformat() for date in dates],
            model_paths=models,
            forecast_frame=forecast,
        )
        published = ParityBacktestRunner(runtime).publish(
            bundle, settings=settings, experiment_id=experiment_id
        )
        factor_reference = (
            publish_factor_values(
                settings,
                registry,
                published["run_id"],
                "model_prediction",
                "demo-model-" + method,
            )
            if forecast is not None
            else None
        )
        query = ExperimentQuery(settings, registry)
        indexed = registry.experiment_page(strategy_id=STRATEGY_ID, q=experiment_id)
        if experiment_id not in {row["experiment_id"] for row in indexed["items"]}:
            raise ValueError("策略目录缺少正式实验")
        query.run(published["run_id"])
        if method == "fundamental":
            trades = pd.read_parquet(bundle / "trades.parquet")
            retired = trades.loc[
                trades.exit_reason.eq("delisting") & trades.symbol.eq("SYN15")
            ]
            if retired.empty or not (pd.to_numeric(retired.gross_pnl) < 0).all():
                raise ValueError("案例三未形成SYN15实际在仓退市损失证据")
        results.append(
            dict(
                method=method,
                **published,
                factor_reference=factor_reference,
            )
        )
    receipt = dict(
        synthetic=True,
        strategy_id=STRATEGY_ID,
        input_lineage=panel.lineage(),
        experiments=results,
    )
    write_json(settings.storage_root / "demo/stage3-receipt.json", receipt)
    return receipt
