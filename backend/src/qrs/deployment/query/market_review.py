"""在固定部署观察代读取已消费的同源行情引用及原始账户权益，不接触券商。"""

import re
from collections import Counter
from functools import partial
from types import SimpleNamespace

import numpy as np
import pandas as pd

from qrs.brokers.accounts.account_snapshots import (
    snapshot_available,
    unique_account_snapshots,
)
from qrs.data.instruments import us_equity_mapping
from qrs.data.instruments.market_data_contracts import MarketMinute
from qrs.data.query.candles import allowed_intervals, feed_candles
from qrs.data.research.input import frozen_feed_contract
from qrs.strategy.query.market_review import (
    candle_activity,
    has_intraday_observations,
    review_symbol,
    select_instrument,
)
from qrs.strategy.query.review_models import (
    ReviewCandles,
    ReviewCapabilities,
    ReviewEquity,
    ReviewEquityPoint,
)


def _consumed_minutes(rows, symbols, instance):
    """按实时输入的实际获知时刻核验逐柱价格，保留有冲突的键，防止其他来源补入。"""
    contracts, evidence, actual, invalid = {}, {}, {}, set()
    currencies = {}
    for row in rows:
        body = row["payload"]
        ref, release = body["input_version"], row["journal_id"]
        if not re.fullmatch(r"[a-f0-9]{64}", ref):
            invalid.add(release)
            continue
        visible, recorded = (
            pd.Timestamp(body["available_at"]),
            pd.Timestamp(row["recorded_at"]),
        )
        for raw in body["bars"]:
            minute = MarketMinute.model_validate(raw)
            symbol = review_symbol(minute.instrument_id, symbols)
            key = symbol, pd.Timestamp(minute.started_at)
            if (
                symbol not in symbols
                or minute.revision
                or not minute.received_at <= visible <= recorded
            ):
                invalid.add(key)
                continue
            currency = "per_record"
            if (
                minute.provider == "ibkr"
                and minute.feed == "realtime"
                and instance.calendar == "XNYS"
                and minute.instrument_id == f"{symbol}.SMART"
            ):
                currency = us_equity_mapping(minute.provider, symbol).currency
            currencies.setdefault(ref, set()).add(currency)
            value = release, ref, pd.Timestamp(minute.ended_at), visible
            prices = minute.open, minute.high, minute.low, minute.close, minute.volume
            if (
                evidence.setdefault(key, value) != value
                or actual.setdefault(key, prices) != prices
            ):
                evidence[key] = None
                invalid.add(key)
    for ref, units in currencies.items():
        contracts[ref] = SimpleNamespace(
            frequency="1m",
            calendar=instance.calendar,
            timezone=instance.timezone,
            price_adjustment="none",
            currency=next(iter(units)) if len(units) == 1 else "per_record",
            time_basis="bar_start",
            data_kind="market_minute",
        )
    return contracts, evidence, actual, invalid


def deployment_review_source(query, deployment_id, revision=None):
    """按本代决策确认每个标的、发布和原生柱，两种来源有冲突时只排除该柱。"""
    published = query.published(deployment_id, revision)
    instance = query.registry.bounded(deployment_id)
    capabilities = ReviewCapabilities(
        source_id=deployment_id,
        revision=str(published["revision"]),
        available=False,
        account_only=not instance.strategy_id
        or published.get("execution_view", {}).get("observation_source") == "statement",
        currency=instance.currency,
    )
    capabilities.scope = published.get("activity_scope", "unknown")
    symbols = set(published.get("review_symbols") or [])
    cutoff = pd.Timestamp(published["generated_at"])
    if instance.end_exclusive is not None:
        cutoff = min(
            cutoff, pd.Timestamp(instance.end_exclusive) - pd.Timedelta(microseconds=1)
        )
    capabilities.through = cutoff.isoformat()
    capabilities.symbols = sorted(symbols)
    snapshots = unique_account_snapshots(
        [
            row
            for row in query._rows(deployment_id, "snapshots", published)
            if snapshot_available(row, cutoff.to_pydatetime())
        ]
    )
    observed = sorted(
        {
            pd.Timestamp(row["at"])
            for row in snapshots
            if pd.Timestamp(row["at"]) <= cutoff
            and row["account"].get("equity") is not None
        }
    )
    capabilities.timezone = instance.timezone
    capabilities.calendar = instance.calendar
    capabilities.has_intraday_equity = has_intraday_observations(
        observed, instance.calendar, instance.timezone
    )
    capabilities.instrument_id = (
        next(iter(symbols))
        if capabilities.scope == "single" and len(symbols) == 1
        else None
    )

    journal_contracts = {}
    contracts = {}
    evidence = {}
    invalid = set()
    actual = {}
    rows = query._rows(deployment_id, "events", published)
    minutes = [
        row
        for row in rows
        if row["kind"] == "consumed_bars"
        and isinstance(row["payload"]["bars"], list)
        and pd.Timestamp(row["recorded_at"]) <= cutoff
    ]
    if minutes:
        # 多个走势图和 K 线共用相同的摘要链。其他证据仅合入本次查询的副本。
        key = (
            "consumed_minutes",
            deployment_id,
            instance.calendar,
            instance.timezone,
            tuple(sorted(symbols)),
            tuple((r["journal_id"], r["source_digest"]) for r in minutes),
        )
        journal_contracts, verified, values, conflicts = query._history.result(
            key, lambda: _consumed_minutes(minutes, symbols, instance)
        )
        evidence.update(verified)
        actual.update(values)
        invalid.update(conflicts)
    for row in rows:
        if pd.Timestamp(row["recorded_at"]) > cutoff:
            continue
        body = row.get("payload", {})
        if row["kind"] == "consumed_bars":
            ref = body["input_version"]
            release = row["journal_id"]
            if isinstance(body["bars"], list):
                continue
            if not re.fullmatch(r"[a-z][a-z0-9_.]*@[a-f0-9]{16}", ref):
                invalid.add(release)
                continue
            if ref not in contracts:
                try:
                    contract, _ = frozen_feed_contract(
                        query.settings, ref, require_research=False
                    )
                except (OSError, ValueError):
                    invalid.add(ref)
                    continue
                if (
                    contract.data_kind
                    not in {"equity_bars", "crypto_bars", "futures_bars"}
                    or contract.calendar == "per_record"
                ):
                    invalid.add(ref)
                    continue
                contracts[ref] = contract
            contract = contracts[ref]
            visible = pd.Timestamp(body["available_at"])
            native = []
            if body["source_bars"]:
                for bar in body["source_bars"]:
                    if bar["symbol"] in body["bars"]:
                        native.append(
                            (
                                bar["symbol"],
                                pd.Timestamp(bar["bar_start"]),
                                pd.Timestamp(bar["bar_end"]),
                                bar,
                            )
                        )
            elif contract.frequency == "1d" and contract.calendar == "XNYS":
                from qrs.data.instruments.calendar import calendar_from

                day = visible.tz_convert(contract.timezone).date().isoformat()
                clock = calendar_from(contract.calendar, day)
                if clock.is_session(day) and clock.session_close(day) == visible:
                    native = [
                        (key, clock.session_open(day), visible, bar)
                        for key, bar in body["bars"].items()
                    ]
            if not native:
                invalid.add(visible)
            for symbol, left, right, bar in native:
                symbol = symbol.removeprefix("BINANCE:spot:").removesuffix(".SMART")
                key = symbol, left
                value = release, ref, right, visible
                prices = tuple(
                    float(bar[k]) for k in ("open", "high", "low", "close", "volume")
                )
                symbols.add(symbol)
                if (
                    not left < right <= visible <= cutoff
                    or evidence.setdefault(key, value) != value
                    or actual.setdefault(key, prices) != prices
                ):
                    evidence[key] = None
                    invalid.add(key)
            continue
        if (
            row["kind"] != "decision_record"
            or pd.Timestamp(body["decision_at"]) > cutoff
        ):
            continue
        ref, release = body.get("input_version"), body.get("release_id")
        if not body.get("instrument_id"):
            continue
        if (
            body.get("deployment_id") != deployment_id
            or row.get("journal_id", release) != release
            or not release
            or not body.get("bar_open_at")
            or not body.get("bar_close_at")
        ):
            invalid.add(row.get("event_id"))
            continue
        left, right = (
            pd.Timestamp(body["bar_open_at"]),
            pd.Timestamp(body["bar_close_at"]),
        )
        visible = pd.Timestamp(body.get("available_at"))
        instrument = body.get("instrument_id")
        if instrument:
            traded = [
                review_symbol(instrument, symbols)
                if symbols
                else instrument.removesuffix(".SMART")
            ]
        else:
            # 组合的真实输入逐标的取自已完成事件，不能用当前组合倒推历史覆盖。
            continue
        if not traded:
            invalid.add(left)
            continue
        if (
            ref not in contracts
            and ref
            and re.fullmatch(r"[a-z][a-z0-9_.]*@[a-f0-9]{16}", ref)
        ):
            try:
                contract, _ = frozen_feed_contract(
                    query.settings, ref, require_research=False
                )
                if (
                    contract.data_kind in {"equity_bars", "crypto_bars", "futures_bars"}
                    and contract.calendar != "per_record"
                ):
                    contracts[ref] = contract
            except (OSError, ValueError):
                invalid.add(left)
        for symbol in traded:
            symbols.add(symbol)
            key = symbol, left
            value = release, ref, right, visible
            if (
                ref not in contracts
                or pd.isna(visible)
                or not left < right <= visible <= pd.Timestamp(body["decision_at"])
                or evidence.setdefault(key, value) != value
            ):
                evidence[key] = None
                invalid.add(key)
    capabilities.symbols = sorted(symbols)
    capabilities.instrument_id = (
        next(iter(symbols))
        if len(symbols) == 1 and capabilities.scope == "single"
        else None
    )
    if len(symbols) > 1:
        capabilities.scope = "portfolio"
    valid = {k: v for k, v in evidence.items() if v}
    if not valid:
        capabilities.reason = "没有可核对的已消费行情区间，保留账户事实"
        return capabilities, None, published
    contracts.update(journal_contracts)
    first = contracts[next(iter(valid.values()))[1]]

    def basis(c):
        """不同币种、价格口径和会话不可直接拼成同一条曲线。"""
        return c.frequency, c.calendar, c.timezone, c.price_adjustment, c.currency

    for key, value in list(valid.items()):
        if basis(contracts[value[1]]) != basis(first):
            invalid.add(key)
            del valid[key]
    refs = sorted({v[1] for v in valid.values()})
    lower = min(key[1] for key in valid)
    upper = max(value[2] for value in valid.values())
    feed, version = (
        refs[0].split("@")
        if len(refs) == 1 and refs[0] not in journal_contracts
        else (None, None)
    )
    if journal_contracts:
        # 允许选择的行情只覆盖有逐柱证据的标的，账户持仓与原始交易范围另行保留。
        coverage = Counter(symbol for symbol, _ in valid)
        capabilities.symbols = sorted(
            coverage, key=lambda symbol: (-coverage[symbol], symbol)
        )
    reasons = []
    if invalid:
        reasons.append("部分区间来源缺失、口径不一致或存在冲突")
    if upper < pd.Timestamp(instance.started_at):
        reasons.append("模拟输入与账户观测分属不同时段")
    capabilities = capabilities.model_copy(
        update=dict(
            available=True,
            feed_id=feed,
            feed_revision=version,
            input_versions=refs,
            reason="，".join(reasons) or None,
            native_interval=first.frequency,
            default_interval=first.frequency,
            price_adjustment=first.price_adjustment,
            intervals=allowed_intervals(first.frequency),
            start=lower.isoformat(),
            end=upper.isoformat(),
            calendar=first.calendar,
            timezone=first.timezone,
            price_currency=first.currency if first.currency != "per_record" else None,
            intraday_equity_reason=None
            if capabilities.has_intraday_equity
            else "本代没有真实日内账户权益观测",
        )
    )
    return (
        capabilities,
        dict(
            **capabilities.model_dump(),
            evidence=valid,
            actual_bars=actual,
            journal_contracts=journal_contracts,
        ),
        published,
    )


def deployment_review_candles(query, deployment_id, revision=None, **filters):
    """行情和复盘活动绑定同一观察代及获知截止。"""
    capabilities, source, published = deployment_review_source(
        query, deployment_id, revision
    )
    if source is None:
        raise ValueError(capabilities.reason)
    source = select_instrument(source, filters.pop("instrument_id", None))
    result = ReviewCandles.model_validate(
        feed_candles(query.settings, source, **filters)
    )
    result.activity = candle_activity(
        partial(query.activity, deployment_id, revision=published["revision"]),
        result.bars,
        deployment_id,
        str(published["revision"]),
        source["instrument_id"],
        capabilities.symbols,
    )
    return result


def _review_sample(points, daily, limit):
    """只选原观测，保留缺口、日终端点、仓位变化和收益风险极值。"""
    if len(points) <= limit:
        return points
    selected = {0, len(points) - 1}
    daily_at = {pd.Timestamp(row["at"]) for row in daily}
    for index, point in enumerate(points):
        if pd.Timestamp(point.at) in daily_at:
            selected.add(index)
        if index:
            previous = points[index - 1]
            if (point.net_position, point.return_pct is None) != (
                previous.net_position,
                previous.return_pct is None,
            ):
                selected.update((index - 1, index))
    for field in ("return_pct", "drawdown_pct"):
        valid = [
            i for i, point in enumerate(points) if getattr(point, field) is not None
        ]
        if valid:
            selected.update(
                (
                    min(valid, key=lambda i: getattr(points[i], field)),
                    max(valid, key=lambda i: getattr(points[i], field)),
                )
            )
    if len(selected) > limit:
        raise ValueError("实际日终端点或仓位变化超过返回上限，请缩小查询窗口")
    buckets = (limit - len(selected)) // 4
    if buckets:
        for part in np.array_split(np.arange(len(points)), buckets):
            for field in ("return_pct", "drawdown_pct"):
                valid = [
                    int(i) for i in part if getattr(points[int(i)], field) is not None
                ]
                if valid:
                    selected.update(
                        (
                            min(valid, key=lambda i: getattr(points[i], field)),
                            max(valid, key=lambda i: getattr(points[i], field)),
                        )
                    )
    return [points[index] for index in sorted(selected)]


def deployment_review_equity(
    query,
    deployment_id,
    revision=None,
    resolution="intraday",
    start=None,
    end=None,
    limit=5000,
):
    """在原资金流核验后的完整路径上统计，再保留真实观测，账户金额不充当收益。"""
    if resolution not in {"day", "intraday"} or not 4 <= limit <= 10000:
        raise ValueError("权益粒度或返回上限无效")
    if any(value and pd.Timestamp(value).tzinfo is None for value in (start, end)):
        raise ValueError("权益窗口须包含时区")
    published = query.published(deployment_id, revision)
    symbols = published.get("review_symbols", [])
    instrument = (
        symbols[0]
        if published.get("activity_scope") == "single" and len(symbols) == 1
        else None
    )
    instance = query.registry.bounded(deployment_id)
    cutoff = pd.Timestamp(published["generated_at"])
    if instance.end_exclusive is not None:
        cutoff = min(
            cutoff, pd.Timestamp(instance.end_exclusive) - pd.Timedelta(microseconds=1)
        )
    snapshots = unique_account_snapshots(
        [
            row
            for row in query._rows(deployment_id, "snapshots", published)
            if snapshot_available(row, cutoff.to_pydatetime())
        ]
    )
    result = query._performance(
        deployment_id,
        published,
        include_allocations=False,
        include_estimate=False,
        include_estimated_allocations=False,
        include_observation_points=True,
    )
    raw = result["daily_points"] if resolution == "day" else result["points"]
    selected = [
        row
        for row in raw
        if (not start or pd.Timestamp(row["at"]) >= pd.Timestamp(start))
        and (not end or pd.Timestamp(row["at"]) < pd.Timestamp(end))
    ]
    prior = [
        row for row in raw if start and pd.Timestamp(row["at"]) < pd.Timestamp(start)
    ]
    baseline = (
        (1 + prior[-1]["return_percent"] / 100)
        if prior and prior[-1]["return_percent"] is not None
        else (1.0 if not prior else None)
    )
    if prior:
        selected.insert(0, prior[-1])
    original = {pd.Timestamp(row["at"]): row for row in snapshots}
    points = []
    peak = baseline
    for row in selected:
        snapshot = original.get(pd.Timestamp(row["at"]))
        account = snapshot["account"] if snapshot else {}
        positions = snapshot["positions"] if snapshot else []
        quantities = [p.get("quantity") for p in positions if p["symbol"] == instrument]
        complete = bool(snapshot and account.get("positions_complete"))
        net = (
            sum(float(value) for value in quantities)
            if complete
            and instrument is not None
            and all(value is not None for value in quantities)
            else None
        )
        instrument_positions = [p for p in positions if p["symbol"] == instrument]
        valued = (
            complete
            and instrument is not None
            and all(
                p.get("market_value") is not None
                and p.get("valuation_currency") == instance.currency
                for p in instrument_positions
            )
        )
        market_value = (
            sum(float(p["market_value"]) for p in instrument_positions)
            if valued
            else None
        )
        value = row["return_percent"]
        drawdown = row["drawdown_percent"]
        if start or resolution == "day":
            if value is not None and peak is not None and peak > 0:
                level = 1 + value / 100
                peak = max(peak, level)
                drawdown = (level / peak - 1) * 100
            else:
                drawdown = None
        points.append(
            ReviewEquityPoint(
                at=row["at"],
                session_date=row.get("date"),
                equity=row["equity"],
                pnl=row["pnl"] - selected[len(points) - 1]["pnl"]
                if points
                and row.get("pnl") is not None
                and selected[len(points) - 1].get("pnl") is not None
                else None,
                cash=account.get("cash"),
                market_value=market_value,
                net_position=net,
                return_pct=value,
                drawdown_pct=drawdown,
            )
        )
    daily = [
        row
        for row in result["daily_points"]
        if (not start or pd.Timestamp(row["at"]) >= pd.Timestamp(start))
        and (not end or pd.Timestamp(row["at"]) < pd.Timestamp(end))
    ]
    daily_values = [
        1 + row["return_percent"] / 100
        for row in daily
        if row["return_percent"] is not None
    ]
    daily_dd = None
    if daily_values and baseline is not None and baseline > 0:
        levels = np.r_[baseline, daily_values]
        daily_dd = float(((levels / np.maximum.accumulate(levels) - 1) * 100).min())
    mapping = {pd.Timestamp(point.at): point for point in points}
    covered = (
        bool(daily)
        and bool(result["return_verified"])
        and all(
            row["equity"] is not None
            and row["return_percent"] is not None
            and pd.Timestamp(row["at"]) in mapping
            and mapping[pd.Timestamp(row["at"])].equity == row["equity"]
            and mapping[pd.Timestamp(row["at"])].return_pct == row["return_percent"]
            for row in daily
        )
    )
    dd = [point.drawdown_pct for point in points if point.drawdown_pct is not None]
    maximum = min(dd) if dd else None
    if (
        covered
        and maximum is not None
        and daily_dd is not None
        and maximum > daily_dd + 1e-8
    ):
        raise ValueError("同范围盘中回撤小于日终回撤，账户观测不一致")
    observed = sum(point.equity is not None for point in points)
    sampled = _review_sample(points, daily if resolution == "intraday" else [], limit)
    reason = (
        (None if covered else "该窗口日终端点覆盖未完整核验，分别报告已观测回撤")
        if result["return_verified"]
        else result.get("return_reason", "资金流尚未完成核验，日内收益保持未知")
    )
    return ReviewEquity(
        source_id=deployment_id,
        revision=str(published["revision"]),
        available=bool(points),
        reason=reason,
        points=sampled,
        observed_count=observed,
        sampled=len(sampled) < len(points),
        max_drawdown_pct=maximum,
        daily_max_drawdown_pct=daily_dd,
        daily_endpoints_covered=covered,
        resolution=resolution,
    )


def deployment_review_positions(query, deployment_id, revision=None, **filters):
    """读取已发布且在截止前获知的逐时完整实仓，沿用账户风险权重。"""
    from qrs.brokers.accounts.futures_economics import position_risk_weight
    from qrs.data.instruments.calendar import session_dates
    from qrs.strategy.query.review_positions import project_positions

    published = query.published(deployment_id, revision)
    instance = query.registry.bounded(deployment_id)
    cutoff = pd.Timestamp(published["generated_at"])
    if instance.end_exclusive:
        cutoff = min(
            cutoff, pd.Timestamp(instance.end_exclusive) - pd.Timedelta(microseconds=1)
        )
    snapshots = unique_account_snapshots(
        [
            r
            for r in query._rows(deployment_id, "snapshots", published)
            if pd.Timestamp(r["at"]) >= pd.Timestamp(instance.started_at)
            and snapshot_available(r, cutoff.to_pydatetime())
        ]
    )
    rows = []
    days = session_dates(
        [row["at"] for row in snapshots], instance.calendar, instance.timezone
    )
    for row, day in zip(snapshots, days, strict=True):
        weights = []
        complete = row["account"].get("positions_complete", False)
        for p in row["positions"]:
            weight = position_risk_weight(p)
            if weight is None:
                complete = False
                break
            symbol = (
                f"{p['symbol']} [{p['con_id']}]"
                if p.get("sec_type") == "FUT"
                else p["symbol"]
            )
            weights.append(
                dict(
                    symbol=symbol,
                    weight=weight / 100,
                    quantity=p.get("quantity"),
                    market_value=p.get("market_value")
                    if p.get("valuation_currency", p.get("currency"))
                    == instance.currency
                    else None,
                )
            )
        rows.append(
            dict(
                at=row["at"],
                date=day,
                complete=complete,
                weights=weights if complete else [],
                reason=None if complete else "逐标的账户估值不完整",
                turnover_ratio_percent=None,
                basis=row["account"].get("allocation_basis"),
            )
        )
    return project_positions(rows, **filters)


def deployment_review_indicators(query, deployment_id, revision, **filters):
    """只用固定发布代原决策中已有的数值，按发布和观察截止隔离重启记录。"""
    from qrs.strategy.indicator_overlays import decision_overlays
    from qrs.strategy.query.review_indicators import review_indicators

    caps, source, published = deployment_review_source(query, deployment_id, revision)

    def frozen():
        """复用决策账本已有的时钟与发布身份，不装配策略。"""
        through = pd.Timestamp(caps.through)
        records = []
        for event in query._rows(deployment_id, "events", published):
            if (
                event["kind"] != "decision_record"
                or pd.Timestamp(event["recorded_at"]) > through
            ):
                continue
            body = event["payload"]
            if (
                body.get("deployment_id") == deployment_id
                and body.get("release_id")
                and pd.Timestamp(body["decision_at"]) <= through
            ):
                records.append(body)
        return [
            point
            for ref in caps.input_versions
            for point in decision_overlays(
                [r for r in records if r.get("input_version") == ref],
                deployment_id,
                caps.native_interval,
                caps.price_adjustment,
                ref,
                caps.revision,
            )
        ]

    return review_indicators(query.settings, source, read_frozen=frozen, **filters)
