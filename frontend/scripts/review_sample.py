"""构造公开的日线复盘响应。稀疏账户、双向成交和纯报表与同一行情窗口对照。"""

import json
from datetime import date, timedelta

DAYS = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(90)]
AT = DAYS[-1] + "T16:00:00Z"
SOURCE = dict(source_id="demo", revision="r1")
RUNTIME = dict(
    access_mode="workspace",
    allow_review=True,
    allow_writes=False,
    login_required=False,
    login_path=None,
    market_color_convention="red_up",
)


def experiment(name, symbols):
    """只登记一个有结果的公开参数组。"""
    variant = dict(
        variant_key="v",
        parameters={},
        status="completed",
        result_run_id=name,
        metrics=dict(currency="USD"),
        validation_sharpe_ratio=None,
        research_metric=None,
        research_sample_count=None,
        research_output_keys=[],
        is_representative=True,
    )
    engine = dict(
        engine_id="demo",
        name="Demo",
        configuration=[],
        extra_metrics=[],
        notes=[],
        capabilities=dict(
            curve_basis="daily_equity",
            rehydratable=False,
            cost_attribution="full",
            available_metrics_only=False,
        ),
    )
    return dict(
        experiment_id=name,
        name=name,
        hypothesis="demo",
        strategy_id="demo",
        strategy_name="Demo",
        strategy_functional_kind=None,
        strategy_business_family=None,
        mode="backtest",
        status="completed",
        created_at=AT,
        source_id="demo",
        dataset_id="demo",
        dataset_revision="r1",
        universe_revision=None,
        symbols=symbols,
        start=DAYS[0],
        end_exclusive="2024-03-31",
        symbol_count=len(symbols),
        variant_count=1,
        completed_variant_count=1,
        failed_variant_count=0,
        selection_status="single",
        selection=None,
        research_targets=[],
        compatibility_warnings=[],
        representative_variant=variant,
        browser_variant=None,
        description=None,
        code_revision="v1",
        data={},
        strategy_parameters={},
        parameter_space={},
        portfolio=None,
        cost=None,
        execution=None,
        evaluation=None,
        performance=None,
        engine=engine,
        variants=[variant],
    )


def deployment(name, endpoint):
    """部署状态版本可刷新，历史查询始终绑定同一个观察代。"""
    statement = name == "statement"
    status = dict(
        deployment_id=name,
        environment="paper",
        strategy_id=None if statement else "demo",
        name=name,
        strategy_name="Demo",
        lifecycle="active",
        execution_gate=dict(state="halted"),
        observation_source="statement" if statement else "execution",
        revision=1,
        data_revision="1",
        view_revision="1",
        generated_at=AT,
        as_of=AT,
        capabilities={},
        notification={},
        extensions=[],
        alerts=[],
        health=dict(status="ok", active_issues=[]),
    )
    if endpoint == "status":
        return status
    if endpoint == "performance":
        return dict(
            data_revision="1",
            selected_basis="actual",
            display_basis="actual",
            chart=dict(
                account=[dict(date=d, value=i) for i, d in enumerate(DAYS)],
                account_drawdowns=[
                    dict(date=d, value=-i % 5 - 4) for i, d in enumerate(DAYS)
                ],
                benchmarks=[],
                aligned=True,
                start=DAYS[0],
                end=DAYS[-1],
                return_percentage=True,
                return_label="Return",
                drawdown_label="Drawdown",
            ),
            deployment_id=name,
            revision=1,
            as_of=AT,
            period_start=DAYS[0],
            currency="USD",
            initial_equity=100,
            baseline_at=DAYS[0],
            equity=189,
            cash_by_currency={"USD": 189},
            position_count=0,
            change_percent=89,
            pnl=89,
            return_verified=True,
            return_status="verified",
            return_as_of=AT,
            return_session_date=DAYS[-1],
            return_reason="",
            net_external_flow=0,
            metric_basis="time_weighted_return",
            source_count=90,
            missing_sessions=[],
            observed_execution_count=0,
            metrics={},
            notes=[],
            normalized_equity=189,
            current_drawdown_percent=0,
            observed_max_drawdown_percent=-4,
            daily_points=[],
        )
    return dict(
        deployment_id=name,
        trading_name=name,
        lifecycle="active",
        schema_version="1.0",
        observation_source=status["observation_source"],
        view_id="demo",
        run_id=None,
        strategy_id=status["strategy_id"],
        environment="paper",
        account_key="demo",
        account_digest="demo",
        created_at=AT,
        generated_at=AT,
        as_of=AT,
        source_sequence=1,
        source_digest=None,
        market_revision=1,
        status_state=status,
        health=dict(
            status="healthy",
            phase="statement_only" if statement else "running",
            runtime_state="DISARMED",
            execute=False,
            can_open=False,
            services={},
            last_market_minute=None,
            last_strategy_minute=None,
            incomplete_transactions=0,
        ),
        account=dict(
            equity=189,
            currency="USD",
            as_of=AT,
            cash_by_currency={"USD": 189},
            positions_complete=True,
        ),
        strategy=dict(
            equity=None,
            cash=None,
            allocated_capital=None,
            currency="USD",
            position_count=0,
            valuation_complete=True,
            fee_pending_count=0,
            market=None,
        ),
        positions=[],
        candidates=[],
        decisions=[],
        orders=[],
        executions=[],
        report=None,
    )


def benchmark(key, bad):
    """目录没有序列，损坏响应在同一天给出冲突值。"""

    def item(code, points):
        """保留同一数据版本。"""
        return dict(
            benchmark_id=code,
            name="Index " + code,
            upstream_symbol=code,
            instrument_name=code,
            relationship="index",
            asset_class="index",
            market="demo",
            calendar="24/7",
            currency="USD",
            timezone="UTC",
            freshness_lag_sessions=0,
            known_market_closures=[],
            source_id="demo",
            dataset_id="demo",
            revision="r1",
            available=True,
            unavailable_reason=None,
            points=points,
        )

    if not key:
        return [item(k, []) for k in "ABC"]
    return [
        item(
            key,
            [
                dict(
                    date=DAYS[0] if bad else d,
                    cumulative_return_percent=i / (2 if key == "A" else 4),
                    drawdown_percent=0,
                )
                for i, d in enumerate(DAYS)
            ],
        )
    ]


def response(name, endpoint, query):
    """行情包含九十日，账户在第十一日缺失一次观测。"""
    single = name == "single"
    statement = name == "statement"
    symbols = ["AAA"] if single else ["AAA", "BBB", "CCC"]
    if name == "dense":
        symbols = [f"S{i:03d}" for i in range(100)]
    if not endpoint and name in ("single", "multi", "dense"):
        return experiment(name, symbols)
    if endpoint in ("status", "performance", ""):
        return deployment(name, endpoint)
    if endpoint == "diagnostics":
        return dict(
            view="account",
            schema_version="1.0",
            run_id=name,
            capabilities={},
            summary={},
            points=[
                dict(
                    date=d,
                    balance=100 + i,
                    net_index=100 + i,
                    gross_index=None,
                    net_drawdown_percent=-(i % 7),
                    gross_drawdown_percent=None,
                    turnover_ratio_percent=None,
                )
                for i, d in enumerate(DAYS)
                if i != 10
            ],
            drawdown_events=[],
            monthly_results=[],
            evaluation_periods={},
        )
    if endpoint == "review-indicators":
        return dict(
            lines=[],
            kind="strategy",
            interval="1d",
            revision="r1",
            input_version="demo",
        )
    if endpoint == "market-review":
        return dict(
            **SOURCE,
            available=not statement,
            account_only=statement,
            scope="single" if single else "portfolio",
            calendar="24/7",
            timezone="UTC",
            symbols=[] if statement else symbols,
            feed_id="daily",
            instrument_id="AAA" if single else None,
            intervals=["1d"],
            default_interval="1d",
            native_interval="1d",
            currency="USD",
            start=DAYS[0],
            end=DAYS[-1],
            common_observation=DAYS[0],
            comparison_timeline=[1704067200 + i * 86400 for i in range(len(DAYS))],
        )
    if endpoint == "activity":
        days = [
            dict(
                session_date=DAYS[i],
                account_marker=k,
                buy_count=int(k in ("buy", "both")),
                sell_count=int(k in ("sell", "both")),
                decision_count=1,
                order_count=1,
            )
            for i, k in [(20, "buy"), (40, "both"), (60, "sell"), (70, None)]
        ]
        return dict(
            **SOURCE,
            scope="portfolio",
            evidence={},
            items=[],
            points=[],
            days=days,
            total=0,
        )
    if endpoint == "review-equity":
        return dict(
            **SOURCE,
            available=True,
            resolution="day",
            points=[
                dict(
                    at=d + "T16:00:00Z",
                    session_date=d,
                    equity=100 + i,
                    return_pct=i,
                    drawdown_pct=-(i % 7),
                )
                for i, d in enumerate(DAYS)
                if i != 10
            ],
        )
    if endpoint == "review-positions":
        weights = [
            dict(symbol=s, weight=w, quantity=50)
            for s, w in zip(symbols, [0.4, 0.2, 0.1], strict=False)
        ]
        total = 0.4 if single else 0.7
        grouped = name == "dense" and query.get("mode") != "full"
        if name == "dense":
            total = 0.8
            weights = [dict(symbol=s, weight=0.008, quantity=10) for s in symbols]
        bands = weights
        if grouped:
            bands = weights[:15] + [
                dict(
                    symbol="其他多头",
                    group_side="long",
                    members=weights[15:],
                    weight=0.68,
                )
            ]
        return dict(
            average=weights[:5],
            latest=symbols[:5],
            held=len(weights),
            blocked=False,
            grouped=grouped,
            rows=[
                dict(
                    date=d,
                    at=d + "T16:00:00Z",
                    complete=True,
                    reason=None,
                    weights=bands,
                    turnover_ratio_percent=None,
                    count=len(weights),
                    long=total,
                    short=0,
                )
                for d in DAYS
            ],
        )
    if endpoint == "candles":
        return dict(
            **SOURCE,
            interval="1d",
            has_more_before=False,
            has_more_after=False,
            gaps=[],
            window_start=DAYS[0],
            window_end=DAYS[-1],
            bars=[
                dict(
                    session_date=d,
                    open_at=d + "T09:00:00Z",
                    close_at=d + "T16:00:00Z",
                    open=100 + i,
                    high=102 + i,
                    low=99 + i,
                    close=101 + i,
                    volume=100,
                )
                for i, d in enumerate(DAYS)
            ],
        )

    def prices(symbol):
        """每个标的从相同基点开始。"""
        return dict(
            symbol=symbol,
            currency="USD",
            base_close=100,
            prices=[
                dict(
                    date=d,
                    at=d + "T16:00:00Z",
                    close=100 + i * (1 + symbols.index(symbol)),
                )
                for i, d in enumerate(DAYS)
            ],
        )

    if endpoint == "review-prices":
        return prices(query["instrument_id"])
    if endpoint == "review-price-batch":
        return dict(
            paths={s: prices(s) for s in json.loads(query["instruments"])}, errors={}
        )
    raise ValueError(endpoint)
