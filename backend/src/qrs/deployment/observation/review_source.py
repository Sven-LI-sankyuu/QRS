"""在观察发布阶段核对已消费行情及账户时点，产出可冻结的复盘来源。"""

import re
from collections import Counter
from types import SimpleNamespace

import pandas as pd

from qrs.brokers.accounts.account_snapshots import (
    snapshot_available,
    unique_account_snapshots,
)
from qrs.data.instruments import us_equity_mapping
from qrs.data.instruments.market_data_contracts import MarketMinute
from qrs.data.query.candles import allowed_intervals
from qrs.data.research.input import frozen_feed_contract
from qrs.strategy.query.market_review import has_intraday_observations, review_symbol


def _consumed_minutes(rows, symbols, instance):
    """按实时输入的实际获知时刻核验逐柱价格，保留有冲突的键，防止其他来源补入。"""
    contracts, evidence, actual, invalid = {}, {}, {}, set()
    currencies, units_by_symbol = {}, {}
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
            key = symbol, minute.started_at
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
                if symbol not in units_by_symbol:
                    units_by_symbol[symbol] = us_equity_mapping(
                        minute.provider, symbol
                    ).currency
                currency = units_by_symbol[symbol]
            currencies.setdefault(ref, set()).add(currency)
            value = release, ref, minute.ended_at, visible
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


def _review_evidence(
    query, instance, capabilities, cutoff, symbols, snapshots, rows, event_key
):
    """从已按发布水位筛过的记录提取同源证据，各标的按同一截止复盘。"""
    deployment_id = capabilities.source_id
    visible_through = cutoff.to_pydatetime()
    snapshots = unique_account_snapshots(
        [row for row in snapshots if snapshot_available(row, visible_through)]
    )
    observed = sorted(
        {
            at
            for row in snapshots
            if row["account"].get("equity") is not None
            and (at := pd.Timestamp(row["at"])) <= cutoff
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
            "view",
            "consumed_minutes",
            deployment_id,
            event_key,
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
        if row["kind"] not in {"consumed_bars", "decision_record"}:
            continue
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
        return capabilities, None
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
    )
