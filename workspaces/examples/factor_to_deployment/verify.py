"""核对实际分数、同源报告、双端恢复和网页查询，并给出单笔成交追溯证据。"""

import json
from pathlib import Path

import pandas as pd

from qrs.api.queries import QueryService
from qrs.config import get_settings
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.experiment.artifacts.validate_bundle import verify_external_bundle
from qrs.experiment.definition.index import Registry
from qrs.io import read_json, read_yaml, write_json
from qrs.storage.event_journal import EventJournal


def require(valid, evidence):
    """优化模式也必须拒绝不满足合同的原件，并给出核查位置。"""
    if not valid:
        raise ValueError(f"验账失败 {evidence}")


def verify_history_timing(run):
    """逐笔核对真实成交有效期及目标表，不能只核对两端分数。"""
    diagnostics = pd.read_parquet(run / "optimizer_diagnostics.parquet")
    timing = {
        pd.Timestamp(row.datetime): json.loads(row.target_json)["timing"]
        for row in diagnostics.itertuples()
    }
    targets = pd.read_parquet(run / "strategy_targets.parquet")
    for row in targets.itertuples():
        contract = timing[pd.Timestamp(row.decision_at)]
        require(
            (pd.Timestamp(row.effective_at) == pd.Timestamp(contract["effective_at"])),
            f"历史目标生效时刻 {run.name} {row.decision_at}",
        )
        require(
            (pd.Timestamp(row.expires_at) == pd.Timestamp(contract["expires_at"])),
            f"历史目标失效时刻 {run.name} {row.decision_at}",
        )
    orders = pd.read_parquet(run / "orders.parquet")
    by_order = {
        row.order_id: timing[pd.Timestamp(row.datetime)] for row in orders.itertuples()
    }
    fills = pd.read_parquet(run / "trades.parquet")
    for row in fills.itertuples():
        require(
            row.order_id in by_order, f"历史成交 {row.trade_id} 缺委托 {row.order_id}"
        )
        contract = by_order[row.order_id]
        require(
            (
                pd.Timestamp(contract["effective_at"])
                <= pd.Timestamp(row.datetime)
                < pd.Timestamp(contract["expires_at"])
            ),
            f"历史成交过期或过早 {run.name} {row.trade_id} 委托 {row.order_id}",
        )
    return len(fills)


def verify_paper_timing(root, events):
    """以持续日志和券商实际逐笔流水核验发单、成交与目标有效期。"""
    decisions = {
        e.payload["decision_id"]: json.loads(e.payload["target_json"])["timing"]
        for e in events
        if e.kind == "strategy_decision"
    }
    submitted = {}
    for event in events:
        if event.kind == "vnpy_submission":
            item = event.payload
            contract = decisions[item["decision_id"]]
            require(
                (
                    pd.Timestamp(contract["effective_at"])
                    <= pd.Timestamp(item["at"])
                    < pd.Timestamp(contract["expires_at"])
                ),
                f"模拟发单有效期 {item['decision_id']} {item['client_id']}",
            )
            require(
                (item["client_id"] not in submitted),
                f"模拟重复发单 {item['client_id']}",
            )
            submitted[item["client_id"]] = contract
    by_order = {}
    for event in events:
        if event.kind == "order_processing_result":
            item = event.payload
            by_order[item["order_id"]] = submitted[item["client_id"]]
    broker = load_deployment_manifest(
        root / "deployments/rank/deployment.yaml"
    ).create_broker(get_settings())
    broker.connect()
    try:
        left = min(pd.Timestamp(c["signal_at"]) for c in decisions.values())
        right = max(pd.Timestamp(c["expires_at"]) for c in decisions.values())
        fills = [
            entry
            for entry in broker.fetch_statement_entries(
                left.to_pydatetime(), right.to_pydatetime()
            )
            if entry.kind == "fill"
        ]
        for entry in fills:
            require(entry.order_id in by_order, f"模拟成交缺委托 {entry.order_id}")
            contract = by_order[entry.order_id]
            require(
                (
                    pd.Timestamp(contract["effective_at"])
                    <= pd.Timestamp(entry.occurred_at)
                    < pd.Timestamp(contract["expires_at"])
                ),
                f"模拟成交有效期 {entry.order_id}",
            )
        require(
            (len(fills) == len(submitted)),
            f"模拟成交与委托数量不符 {len(fills)}/{len(submitted)}",
        )
        return fills
    finally:
        broker.disconnect()


def verify(root, result):
    """从原件独立核验历史和持续事实，不把两种撮合的权益强行视为相同。"""
    first = result["backtests"][0]
    run = Path(first["path"])
    bundle = verify_external_bundle(run / "canonical")
    trades = pd.read_parquet(run / "trades.parquet")
    orders = pd.read_parquet(run / "orders.parquet")
    equity = pd.read_parquet(run / "equity.parquet")
    factors = pd.read_parquet(run / "factors.parquet")
    diagnostics = pd.read_parquet(run / "optimizer_diagnostics.parquet")
    positions = pd.read_parquet(run / "positions.parquet")
    require(
        (
            not positions.empty
            and positions[positions.date.eq(positions.date.max())].position.eq(0).all()
        ),
        f"历史终仓 {run.name} {positions.date.max()}",
    )
    require(
        (equity.iloc[0].balance == 10000 and equity.iloc[0].market_value == 0),
        f"历史期初资产 {run.name}",
    )
    expected = {}
    for row in diagnostics.itertuples():
        at = pd.Timestamp(row.datetime).tz_convert("UTC").isoformat()
        expected[at] = row
        if isinstance(row.scores_json, str):
            score = json.loads(row.scores_json)
            actual = factors.loc[
                (factors.output_key == "multi_factor_score")
                & (factors.stage == "combined")
                & pd.to_datetime(factors.decision_at, utc=True).eq(row.datetime)
            ]
            actual = {
                r.instrument_id.split(":")[-1].removesuffix(".SMART"): r.value
                for r in actual.itertuples()
            }
            require(
                (set(actual) == {s.removesuffix(".SMART") for s in score}),
                f"历史分数范围 {at}",
            )
            for symbol, value in score.items():
                require(
                    (abs(actual[symbol.removesuffix(".SMART")] - value) < 1e-9),
                    f"历史分数 {at} {symbol}",
                )
    journal_path = (
        root
        / "storage/deployments"
        / result["paper"]["deployment"]
        / "journals/rank-v1"
    )
    journal = EventJournal(
        JournalIdentity.model_validate(read_json(journal_path / "run.json")),
        journal_path,
        readonly=True,
    )
    events = journal.load_events()
    shutdowns = [e.payload["state"] for e in events if e.kind == "vnpy_shutdown"]
    require(
        shutdowns == ["running", "detached"] * 2,
        f"模拟分段释放 {journal_path.name} {shutdowns}",
    )
    source = read_yaml(run / "run.yaml")["resolved_config"]["data"]
    comparison = read_json(root / "storage/release/source-experiment-comparison.json")
    identity = source["feed_id"] + "@" + source["revision"]
    if (
        comparison.get("fixed_replay_run_id") != first["run"]
        or comparison["source_experiment_id"] != first["experiment"]
        or any(
            comparison["source_data"][k] != source[k]
            for k in ("feed_id", "revision", "symbols")
        )
        or any(
            e.payload["decision"]["input_version"] != identity
            for e in events
            if e.kind == "deployment_input"
        )
        or any(
            e.payload["input_version"] != identity
            for e in events
            if e.kind == "decision_record"
        )
    ):
        raise ValueError("固定回放来源、运行或输入版本不一致")
    from qrs.deployment.releases.replay import check_journal, replay_proof

    proof = replay_proof(
        get_settings(),
        source,
        read_yaml(run / "run.yaml")["resolved_config"]["strategy_parameters"],
    )
    if read_json(root / "storage/release/replay-inputs.json")["inputs"] != proof:
        raise ValueError("发布回放依据与数据池原件不一致")
    check_journal(proof, events, complete=True)
    history_timed_fills = [
        verify_history_timing(Path(item["path"])) for item in result["backtests"]
    ]
    paper_fills = verify_paper_timing(root, events)
    paper_timed_fills = len(paper_fills)
    completed = [e.payload for e in events if e.kind == "deployment_complete"]
    decisions = [e.payload for e in events if e.kind == "strategy_decision"]
    inputs = [e.payload for e in events if e.kind == "deployment_input"]
    bars = result.get("source_bars", len(equity))
    require(
        (len(inputs) == bars and len(completed) == bars),
        f"模拟行情与完成记录 {first['run']} {len(inputs)}/{len(completed)}/{bars}",
    )
    require(
        (len(decisions) == len(expected)),
        f"模拟决策数量 {first['run']} {len(decisions)}/{len(expected)}",
    )
    require(
        [d["input_at"] for d in decisions] == list(expected),
        f"模拟决策时点 {first['run']}",
    )
    for item in decisions:
        row = expected[item["input_at"]]
        for name in (
            "raw_components_json",
            "processed_components_json",
            "scores_json",
            "selected_json",
        ):
            if name in item:
                require(
                    (json.loads(item[name]) == json.loads(getattr(row, name))),
                    f"模拟决策 {item['decision_id']} {name}",
                )
        require(
            (
                json.loads(item["target_json"])["weights"]
                == json.loads(row.target_json)["weights"]
            ),
            f"模拟权重 {item['decision_id']}",
        )
    final = next(e for e in reversed(events) if e.kind == "vnpy_checkpoint").payload
    require(
        (final["variables"]["factor_state"]["rule"]["count"] == bars),
        f"模拟最终检查点 {first['run']} {bars}",
    )
    fill = trades.iloc[0]
    order = orders.loc[orders.order_id.eq(fill.order_id)].iloc[0]
    decision = expected[pd.Timestamp(order.datetime).tz_convert("UTC").isoformat()]
    trace = dict(
        trade_id=fill.trade_id,
        order_id=fill.order_id,
        instrument=fill.vt_symbol,
        fill_at=pd.Timestamp(fill.datetime).isoformat(),
        decision_at=pd.Timestamp(order.datetime).isoformat(),
        raw=json.loads(decision.raw_components_json),
        scores=json.loads(decision.scores_json),
        context=json.loads(decision.context_json),
        source_run=result["research"]["run"],
    )
    query = QueryService(get_settings(), Registry(get_settings()))
    points = query.run_equity(first["run"])
    require((len(points) == len(equity)), f"查询权益长度 {first['run']}")
    for index, (point, balance) in enumerate(
        zip(points, equity.balance, strict=True), 1
    ):
        require(
            (abs(point["balance"] - balance) < 1e-8),
            f"查询权益 {first['run']} 第 {index} 行",
        )
    comparison = query.result_comparison([r["experiment"] for r in result["backtests"]])
    write_json(root / "comparison.json", comparison)
    from decimal import Decimal

    from shadow import execution_report, same_conditions

    shadow = same_conditions(
        inputs,
        expected,
        run,
        read_yaml(run / "run.yaml")["resolved_config"]["strategy_parameters"],
    )
    if equity.commission.ne(0).any() or equity.slippage.ne(0).any():
        raise ValueError("本例只验收零历史费用的独立成交")
    independent = execution_report(
        events,
        trades,
        orders,
        paper_fills,
        Decimal(result["paper"]["equity"]) - Decimal(str(equity.iloc[-1].balance)),
    )
    if independent["status"] != "determined":
        raise ValueError(f"存在未解释的执行差额 {independent}")
    evidence = dict(
        same_conditions=shadow,
        independent_execution=independent,
        status="verified",
        vnpy_shutdown=shutdowns,
        decisions=len(decisions),
        source_bars=len(inputs),
        backtest_fills=len(trades),
        native_final_equity=float(equity.iloc[-1].balance),
        paper_final_equity=result["paper"]["equity"],
        canonical_digest=bundle.core_digest,
        query_curve_points=len(points),
        execution_difference="next-session open vs visible quote; independent ledgers",
        timing=dict(
            history_fills=history_timed_fills,
            paper_fills=paper_timed_fills,
            early_or_expired=0,
        ),
        trace=trace,
    )
    write_json(root / "verification.json", evidence)
    return evidence
