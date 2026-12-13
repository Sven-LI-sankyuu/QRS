"""两步受控收益差归因；同输入重算信号，再按固定顺序替换执行条件，保留残差。"""

from datetime import datetime
from decimal import Decimal

from qrs.strategy.definition.core import (
    StrategyContext,
    TargetDecision,
    TargetWeightCore,
    restore_core,
)

COMPONENTS = (
    "signal_drift",
    "constraint_and_rounding_drift",
    "timing_and_slippage_drift",
    "fee_and_financing_drift",
    "unexplained_residual",
)
STAGES = ("reference", "signal", "constraints", "execution", "costs")


def analyse_shadow_diff(
    store, *, core_loader, replay, actual_pnl, reference_pnl, start=None, end=None
):
    """按决策当时 Release 和状态重算；replay 在相同输入上逐项替换冻结执行假设。

    replay 返回该步累计收益，actual/reference 使用同一资金单位。
    缺少输入、检查点或发布实现时返回 undeterminable，业务计算错误继续向外抛出。
    """
    evidence = [e.payload for e in store.iter_kind_events({"generic_decision"})]
    evidence = [
        row
        for row in evidence
        if (start is None or row["at"] >= start.isoformat())
        and (end is None or row["at"] < end.isoformat())
    ]
    if not evidence:
        return dict(status="undeterminable", reason="missing_decision_evidence")
    required = {"context", "state_before", "decision", "release_id", "at"}
    if any(not required <= row.keys() for row in evidence):
        return dict(status="undeterminable", reason="incomplete_decision_evidence")
    totals = {stage: Decimal(0) for stage in STAGES}
    releases, decisions = [], []
    for row in evidence:
        core = core_loader(row["release_id"])
        if core is None:
            return dict(
                status="undeterminable",
                reason="missing_frozen_release",
                release_id=row["release_id"],
            )
        restore_core(core, row["state_before"])
        context = StrategyContext.model_validate(row["context"])
        if (
            hasattr(core, "on_preopen")
            and context.features.get("event_kind") == "preopen"
        ):
            core.on_preopen(context)
        recomputed = (
            core.decide(context)
            if isinstance(core, TargetWeightCore)
            else core.on_bar(context)
        )
        expected = row["decision"]["target"] or row["decision"]["intents"]
        result = (
            recomputed.model_dump(mode="json")
            if isinstance(recomputed, TargetDecision)
            else [i.model_dump(mode="json") for i in recomputed]
        )
        decisions.append(
            dict(
                decision_id=row["decision"]["decision_id"],
                signal_equal=result == expected,
            )
        )
        releases.append(row["release_id"])
        for stage in STAGES:
            value = replay(stage, row, recomputed)
            if value is None:
                return dict(
                    status="undeterminable",
                    reason="missing_execution_counterfactual",
                    stage=stage,
                )
            totals[stage] += Decimal(str(value))
    values = [
        totals[b] - totals[a] for a, b in zip(STAGES[:-1], STAGES[1:], strict=True)
    ]
    total = Decimal(str(actual_pnl)) - Decimal(str(reference_pnl))
    values.append(total - sum(values, Decimal(0)))
    return dict(
        status="determined",
        scope_start=start.isoformat() if start else None,
        scope_end=end.isoformat() if end else None,
        total_difference=str(total),
        components={k: str(v) for k, v in zip(COMPONENTS, values, strict=True)},
        releases=list(dict.fromkeys(releases)),
        decisions=decisions,
    )


def stored_shadow_report(stores, *, start=None, end=None):
    """CLI 只读已重放的证据；无反事实工件时如实返回不可判定。"""
    reports = []
    for store in stores:
        matching = [
            event.payload
            for event in store.iter_kind_events({"shadow_diff"})
            if event.payload.get("scope_start")
            == (start.isoformat() if start else None)
            and event.payload.get("scope_end") == (end.isoformat() if end else None)
        ]
        if matching:
            reports.append(matching[-1])
    if not reports:
        return dict(
            status="undeterminable", reason="missing_replayed_counterfactual_evidence"
        )
    return _sum_reports(
        reports, start.isoformat() if start else None, end.isoformat() if end else None
    )


def _sum_reports(reports, start, end):
    """仅对同一期间、已对平的发布归因金额求和。"""
    total, components = Decimal(0), dict.fromkeys(COMPONENTS, Decimal(0))
    for report in reports:
        if report["status"] != "determined":
            return report
        total += Decimal(report["total_difference"])
        for key in COMPONENTS:
            components[key] += Decimal(report["components"][key])
    if sum(components.values(), Decimal(0)) != total:
        raise ValueError("归因证据未对平")
    return dict(
        status="determined",
        scope_start=start,
        scope_end=end,
        total_difference=str(total),
        components={k: str(v) for k, v in components.items()},
        reports=reports,
    )


def replay_recorded_shadow(store, *, start=None, end=None, core_loader=None):
    """由实际决策、行情路径和成交重算区间收益，明确保留未归属现金残差。

    固定顺序为重算目标、原始目标、数量约束、实际成交、实际费用。
    持仓按下一决策前最后实际观察估值；缺输入或执行末值时返回不可判定。
    """
    from qrs.brokers.contracts import BrokerQuote, BrokerSymbolSpec
    from qrs.brokers.orders.intent import OrderIntent
    from qrs.strategy.definition.core import PortfolioView

    events = list(store.iter_events())
    decisions = [
        e
        for e in events
        if e.kind == "generic_decision"
        and (start is None or e.recorded_at >= start)
        and (end is None or e.recorded_at < end)
    ]
    if not decisions:
        return dict(status="undeterminable", reason="missing_decision_evidence")
    total, components, releases = Decimal(0), dict.fromkeys(COMPONENTS, Decimal(0)), []
    for decision_event in decisions:
        evidence = decision_event.payload
        next_sequence = next(
            (
                e.sequence
                for e in events
                if e.kind == "generic_decision" and e.sequence > decision_event.sequence
            ),
            float("inf"),
        )
        interval = [
            e
            for e in events
            if decision_event.sequence < e.sequence < next_sequence
            and (end is None or e.recorded_at < end)
        ]
        executions = [e.payload for e in interval if e.kind == "generic_execution"]
        if not executions:
            return dict(status="undeterminable", reason="missing_execution_path")
        core = (
            core_loader(evidence["release_id"])
            if core_loader
            else _recorded_core(evidence)
        )
        if core is None:
            return dict(status="undeterminable", reason="missing_verified_core_recipe")
        restore_core(core, evidence["state_before"])
        context = StrategyContext.model_validate(evidence["context"])
        if (
            hasattr(core, "on_preopen")
            and context.features.get("event_kind") == "preopen"
        ):
            core.on_preopen(context)
        recomputed = (
            core.decide(context)
            if isinstance(core, TargetWeightCore)
            else core.on_bar(context)
        )
        original = evidence["decision"]
        if original["target"]:
            timing = TargetDecision.model_validate(original["target"]).timing
            effective_at, expires_at = timing.effective_at, timing.expires_at
        else:
            old_intents = [OrderIntent.model_validate(i) for i in original["intents"]]
            if not old_intents:
                continue
            activations = {(i.effective_at, i.expires_at) for i in old_intents}
            effective_at = min(pair[0] for pair in activations)
            expires_at = max(pair[1] for pair in activations)
        active = [
            row
            for row in executions
            if effective_at <= datetime.fromisoformat(row["at"]) < expires_at
        ]
        if not active:
            return dict(status="undeterminable", reason="missing_activation_quote")
        first, last = active[0], executions[-1]
        initial = context.portfolio
        ending = PortfolioView.model_validate(last["portfolio"])
        quotes = {s: BrokerQuote.model_validate(q) for s, q in first["quotes"].items()}
        final_quotes = {
            s: BrokerQuote.model_validate(q) for s, q in last["quotes"].items()
        }
        specs = {
            s: BrokerSymbolSpec.model_validate(v) for s, v in first["specs"].items()
        }

        def desired(target, initial=initial, quotes=quotes, specs=specs):
            """用激活时报价计算未取整理论目标，资金基数与完整目标语义保持一致。"""
            if not isinstance(target, TargetDecision):
                quantities = dict(initial.quantities)
                for intent in target:
                    quantities[intent.symbol] = quantities.get(
                        intent.symbol, Decimal(0)
                    ) + intent.quantity * (1 if intent.side == "buy" else -1)
                return quantities
            quantities = (
                dict(initial.quantities)
                if target.semantics == "incremental"
                else dict.fromkeys(initial.quantities, Decimal(0))
            )
            capital = (
                initial.equity if target.capital_basis == "equity" else initial.cash
            )
            for symbol, weight in target.weights.items():
                price = quotes[symbol].ask if weight >= 0 else quotes[symbol].bid
                quantities[symbol] = (
                    capital
                    * (1 - target.cash_buffer)
                    * weight
                    / (price * specs[symbol].contract_size)
                )
            return quantities

        def pnl(
            quantities,
            initial=initial,
            context=context,
            quotes=quotes,
            final_quotes=final_quotes,
            specs=specs,
        ):
            """初始持仓承担激活前价格变化，新目标承担激活后价格变化。"""
            value = Decimal(0)
            for symbol in set(initial.quantities) | set(quantities):
                held, target = (
                    initial.quantities.get(symbol, Decimal(0)),
                    quantities.get(symbol, Decimal(0)),
                )
                mark0 = (
                    context.quotes[symbol].bid
                    if held >= 0
                    else context.quotes[symbol].ask
                )
                mark1 = quotes[symbol].ask if target - held >= 0 else quotes[symbol].bid
                mark2 = (
                    final_quotes[symbol].bid
                    if target >= 0
                    else final_quotes[symbol].ask
                )
                value += (held * (mark1 - mark0) + target * (mark2 - mark1)) * specs[
                    symbol
                ].contract_size
            return value

        def bar_pnl(
            intents,
            observations=executions,
            initial=initial,
            context=context,
            final_quotes=final_quotes,
            specs=specs,
        ):
            """每条意图在自己的有效区间按首个可成交报价虚拟成交。"""
            quantities = dict(initial.quantities)
            cash_delta = Decimal(0)
            for intent in intents:
                for observation in observations:
                    moment = datetime.fromisoformat(observation["at"])
                    if not intent.effective_at <= moment < intent.expires_at:
                        continue
                    quote = BrokerQuote.model_validate(
                        observation["quotes"][intent.symbol]
                    )
                    price = quote.ask if intent.side == "buy" else quote.bid
                    if intent.limit_price is not None and (
                        (intent.side == "buy" and price > intent.limit_price)
                        or (intent.side == "sell" and price < intent.limit_price)
                    ):
                        continue
                    delta = intent.quantity * (1 if intent.side == "buy" else -1)
                    quantities[intent.symbol] = (
                        quantities.get(intent.symbol, Decimal(0)) + delta
                    )
                    cash_delta -= delta * price * specs[intent.symbol].contract_size
                    break
            for symbol in set(initial.quantities) | set(quantities):
                held, final = (
                    initial.quantities.get(symbol, Decimal(0)),
                    quantities.get(symbol, Decimal(0)),
                )
                price0 = (
                    context.quotes[symbol].bid
                    if held >= 0
                    else context.quotes[symbol].ask
                )
                price1 = (
                    final_quotes[symbol].bid if final >= 0 else final_quotes[symbol].ask
                )
                cash_delta += (final * price1 - held * price0) * specs[
                    symbol
                ].contract_size
            return cash_delta

        reference = (
            pnl(desired(recomputed)) if original["target"] else bar_pnl(recomputed)
        )
        signal = (
            pnl(desired(TargetDecision.model_validate(original["target"])))
            if original["target"]
            else bar_pnl(old_intents)
        )
        translations = [
            e.payload["plan"]
            for e in interval
            if e.kind == "generic_translation"
            and e.payload["decision_id"] == original["decision_id"]
        ]
        if original["target"]:
            if not translations:
                return dict(
                    status="undeterminable", reason="missing_translation_evidence"
                )
            plan = next(
                (row for row in translations if row["phase"] == "increase"),
                translations[0],
            )
            quantities = {s: Decimal(q) for s, q in plan["target_quantities"].items()}
            for symbol, missing in plan["deferred"].items():
                direction = (
                    1
                    if quantities[symbol] >= initial.quantities.get(symbol, Decimal(0))
                    else -1
                )
                quantities[symbol] -= direction * Decimal(missing)
        else:
            quantities = desired(old_intents)
        constrained = pnl(quantities) if original["target"] else signal
        actual_gross = Decimal(0)
        for symbol in set(initial.quantities) | set(ending.quantities):
            held = initial.quantities.get(symbol, Decimal(0))
            final = ending.quantities.get(symbol, Decimal(0))
            start_quote, finish_quote = context.quotes[symbol], final_quotes[symbol]
            mark0 = start_quote.bid if held >= 0 else start_quote.ask
            mark1 = finish_quote.bid if final >= 0 else finish_quote.ask
            actual_gross += (final * mark1 - held * mark0) * specs[symbol].contract_size
        fees = Decimal(0)
        for event in interval:
            if event.kind == "generic_cash":
                fees -= Decimal(event.payload.get("swap", "0"))
                if event.payload["kind"] == "adjustment":
                    actual_gross += Decimal(event.payload["cash_amount"])
                continue
            if event.kind != "generic_fill":
                continue
            fill = event.payload
            symbol, quantity = fill["symbol"], Decimal(fill["quantity"])
            actual_gross -= (
                quantity * Decimal(fill["price"]) * specs[symbol].contract_size
            )
            fees += Decimal(fill["commission"])
        actual = ending.equity - initial.equity
        differences = [
            signal - reference,
            constrained - signal,
            actual_gross - constrained,
            -fees,
        ]
        differences.append(actual - reference - sum(differences, Decimal(0)))
        total += actual - reference
        for key, value in zip(COMPONENTS, differences, strict=True):
            components[key] += value
        releases.append(evidence["release_id"])
    return dict(
        status="determined",
        scope_start=start.isoformat() if start else None,
        scope_end=end.isoformat() if end else None,
        total_difference=str(total),
        components={key: str(value) for key, value in components.items()},
        releases=list(dict.fromkeys(releases)),
    )


def _recorded_core(evidence):
    """只加载已登记核心且源码摘要相同的构造配方，变化或缺失明确不可判定。"""
    import hashlib
    import inspect
    from pathlib import Path

    from qrs.strategy.definition.registry import get_strategy

    recipe = evidence.get("core_recipe")
    if not recipe:
        return None
    strategy_id = evidence.get("strategy_id")
    if strategy_id is None:
        return None
    _, factory, _ = get_strategy(strategy_id)
    module = inspect.getmodule(factory)
    if module is None or not getattr(module, "__file__", None):
        return None
    if (
        factory.__name__ == recipe["factory"]
        and factory.__module__ == recipe["module"]
        and hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
        == recipe["source_sha256"]
    ):
        return factory(**recipe["parameters"])
    return None


def deployment_shadow_report(
    settings, deployment_id, *, start=None, end=None, stored_only=False
):
    """复用冻结决策和只读事件账本，汇总单部署的四项偏差与残差。"""
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.storage.event_journal import EventJournal

    if any(
        moment is not None and moment.utcoffset() is None for moment in (start, end)
    ):
        raise ValueError("归因起止时间必须包含时区")
    if start is not None and end is not None and start >= end:
        raise ValueError("归因起止时间须满足 start < end")
    registry = Deployments(settings)
    deployment = registry.get(deployment_id)
    if stored_only and not deployment.strategy_id:
        return {"status": "not_applicable", "reason": "account_observation_only"}
    stores = []
    for path in sorted(
        (registry.directory(deployment_id) / "journals").glob("*/run.json")
    ):
        identity = JournalIdentity.model_validate_json(path.read_bytes())
        if (identity.deployment_id, identity.release_id, identity.strategy_id) != (
            deployment_id,
            path.parent.name,
            deployment.strategy_id,
        ):
            raise ValueError("归因日志与部署或发布身份不符")
        stores.append(EventJournal(identity, path.parent, readonly=True))
    if stored_only:
        reports = []
        for store in stores:
            saved = store.latest_payload("shadow_diff")
            if saved is not None:
                reports.append({**saved, "release_id": store.config.release_id})
        if not reports:
            return {"status": "missing_report"}
        periods = {(r.get("scope_start"), r.get("scope_end")) for r in reports}
        if len(reports) != len(stores) or len(periods) != 1:
            return dict(
                status="undeterminable",
                reason="各发布的报告覆盖区间不完整或不一致",
                currency=deployment.currency,
                reports=reports,
            )
        report = _sum_reports(reports, *periods.pop())
        return {**report, "currency": deployment.currency}
    report = stored_shadow_report(stores, start=start, end=end)
    if report["status"] == "undeterminable":
        replays = [
            replay_recorded_shadow(store, start=start, end=end) for store in stores
        ]
        if len(replays) == 1:
            report = replays[0]
        elif replays:
            from decimal import Decimal

            if all(r["status"] == "determined" for r in replays):
                report = dict(
                    status="determined",
                    total_difference=str(
                        sum(
                            (Decimal(r["total_difference"]) for r in replays),
                            Decimal(0),
                        )
                    ),
                    components={
                        k: str(
                            sum(
                                (Decimal(r["components"][k]) for r in replays),
                                Decimal(0),
                            )
                        )
                        for k in COMPONENTS
                    },
                    reports=replays,
                )
            else:
                report = next(r for r in replays if r["status"] != "determined")
    return report


def closed_execution_diff(reference, actual, total):
    """对照两本已平仓的逐笔账，按决策时刻、标的和方向配对，金额差独立验算。"""
    from collections import defaultdict

    def aggregate(rows):
        """同一决策分次成交按数量加权，保留实际佣金。"""
        groups = defaultdict(lambda: [Decimal(0)] * 3)
        for row in rows:
            key = (row["signal"], row["symbol"], row["side"])
            if key[2] not in {"buy", "sell"} or row["quantity"] <= 0:
                raise ValueError("成交方向或数量无效")
            group = groups[key]
            group[0] += row["quantity"]
            group[1] += row["price"] * row["quantity"]
            group[2] += row["commission"]
        return groups

    left, right = aggregate(reference), aggregate(actual)
    components = dict.fromkeys(COMPONENTS, Decimal(0))
    differences = []
    for key in sorted(left.keys() | right.keys()):
        a, turn_a, fee_a = left[key]
        b, turn_b, fee_b = right[key]
        sign = 1 if key[2] == "sell" else -1
        if not a or not b:
            return dict(
                status="undeterminable",
                reason="unpaired_fill",
                first_unpaired=key,
                total_difference=str(total),
            )
        price_a, price_b = turn_a / a, turn_b / b
        components["constraint_and_rounding_drift"] += sign * (b - a) * price_a
        components["timing_and_slippage_drift"] += sign * b * (price_b - price_a)
        components["fee_and_financing_drift"] += fee_a - fee_b
        if left[key] != right[key]:
            differences.append(
                dict(
                    signal=key[0],
                    symbol=key[1],
                    side=key[2],
                    history_price=str(price_a),
                    paper_price=str(price_b),
                    history_quantity=str(a),
                    paper_quantity=str(b),
                    delta=str(sign * (turn_b - turn_a) + fee_a - fee_b),
                )
            )
    components["unexplained_residual"] = total - sum(components.values())
    return dict(
        status="determined"
        if not components["unexplained_residual"]
        else "undeterminable",
        components={k: str(v) for k, v in components.items()},
        total_difference=str(total),
        first_difference=differences[0] if differences else None,
        differences=differences,
    )
