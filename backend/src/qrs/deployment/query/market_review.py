"""在固定部署观察代读取已消费的同源行情引用及原始账户权益，不接触券商。"""

import re
from functools import partial

import numpy as np
import pandas as pd

from qrs.brokers.accounts.account_snapshots import (
    snapshot_available,
    unique_account_snapshots,
)
from qrs.data.query.candles import allowed_intervals, feed_candles
from qrs.data.research.input import frozen_feed_contract
from qrs.strategy.query.market_review import (
    candle_activity,
    has_intraday_observations,
    select_instrument,
)
from qrs.strategy.query.review_models import (
    ReviewCandles,
    ReviewCapabilities,
    ReviewEquity,
    ReviewEquityPoint,
)


def deployment_review_source(query, deployment_id, revision=None):
    """仅从本代已消费决策中确认精确版本，跨版本价格不自动拼接。"""
    published = query.published(deployment_id, revision)
    instance = query.registry.bounded(deployment_id)
    capabilities = ReviewCapabilities(
        source_id=deployment_id,
        revision=str(published["revision"]),
        available=False,
        currency=instance.currency,
    )
    capabilities.scope = published.get("activity_scope", "unknown")
    refs = set()
    symbols = set(published.get("review_symbols") or [])
    unresolved = False
    input_bounds = []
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
    for row in query._rows(deployment_id, "events", published):
        body = row.get("payload", {})
        if (
            row["kind"] != "decision_record"
            or pd.Timestamp(row["recorded_at"]) > cutoff
            or pd.Timestamp(body["decision_at"]) > cutoff
        ):
            continue
        value = body.get("input_version")
        if value and re.fullmatch(r"[a-z][a-z0-9_.]*@[a-f0-9]{16}", value):
            refs.add(value)
            if body.get("bar_open_at") and body.get("bar_close_at"):
                input_bounds.append(
                    (
                        pd.Timestamp(body["bar_open_at"]),
                        pd.Timestamp(body["bar_close_at"]),
                    )
                )
        else:
            unresolved = True
        if capabilities.scope == "single" and body.get("instrument_id"):
            symbols.add(body["instrument_id"].removesuffix(".SMART"))
    capabilities.symbols = sorted(symbols)
    if (
        unresolved
        or len(refs) != 1
        or not symbols
        or (capabilities.scope == "single" and len(symbols) != 1)
    ):
        capabilities.reason = (
            "本代缺少唯一可核对的已消费行情版本和交易范围，价格保持不可用"
        )
        return capabilities, None, published
    reference = next(iter(refs))
    try:
        contract, manifest = frozen_feed_contract(
            query.settings, reference, require_research=False
        )
    except (ValueError, OSError) as error:
        capabilities.reason = f"已消费行情核验失败：{error}"
        return capabilities, None, published
    if (
        contract.data_kind not in {"equity_bars", "crypto_bars", "futures_bars"}
        or contract.calendar == "per_record"
    ):
        capabilities.reason = "冻结来源尚未提供可核对的单资产 OHLC 会话合同"
        return capabilities, None, published
    capabilities.instrument_id = (
        next(iter(symbols)) if capabilities.scope == "single" else None
    )
    lower = max(
        pd.Timestamp(instance.started_at),
        pd.Timestamp(manifest["start"], tz=contract.timezone),
    )
    upper = min(cutoff, pd.Timestamp(manifest["end_exclusive"], tz=contract.timezone))
    if lower >= upper and input_bounds and instance.environment == "paper":
        lower = max(
            min(left for left, _ in input_bounds),
            pd.Timestamp(manifest["start"], tz=contract.timezone),
        )
        upper = min(max(right for _, right in input_bounds), upper)
        capabilities.reason = "模拟输入与账户观测分属不同时间，按各自实际时刻展示"
    if lower >= upper:
        capabilities.reason = "已消费的冻结行情版本未覆盖该部署的实际观测期间"
        return capabilities, None, published
    for row in snapshots if capabilities.instrument_id else []:
        if pd.Timestamp(row["at"]) < pd.Timestamp(instance.started_at):
            continue
        if not row["account"].get("positions_complete") or any(
            p.get("quantity") is None
            or (p["symbol"] != capabilities.instrument_id and float(p["quantity"]) != 0)
            for p in row["positions"]
        ):
            capabilities.reason = "账户单资产持仓范围未完整核验，保留账户组合视图"
            return capabilities, None, published
    has_intraday = has_intraday_observations(
        observed, contract.calendar, contract.timezone
    )
    feed, version = reference.split("@")
    capabilities = capabilities.model_copy(
        update=dict(
            available=True,
            feed_id=feed,
            feed_revision=version,
            native_interval=contract.frequency,
            default_interval=contract.frequency,
            price_adjustment=contract.price_adjustment,
            intervals=allowed_intervals(contract.frequency),
            start=lower.isoformat(),
            end=upper.isoformat(),
            calendar=contract.calendar,
            timezone=contract.timezone,
            currency=instance.currency,
            price_currency=contract.currency
            if contract.currency != "per_record"
            else None,
            has_intraday_equity=has_intraday,
            intraday_equity_reason=None
            if has_intraday
            else "本代没有真实日内账户权益观测",
        )
    )
    return (
        capabilities,
        {**capabilities.model_dump(), "through": cutoff.isoformat()},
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
    capabilities, _, published = deployment_review_source(
        query, deployment_id, revision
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
        quantities = [
            p.get("quantity")
            for p in positions
            if p["symbol"] == capabilities.instrument_id
        ]
        complete = bool(snapshot and account.get("positions_complete"))
        net = (
            sum(float(value) for value in quantities)
            if complete
            and capabilities.instrument_id is not None
            and all(value is not None for value in quantities)
            else None
        )
        instrument_positions = [
            p for p in positions if p["symbol"] == capabilities.instrument_id
        ]
        valued = (
            complete
            and capabilities.instrument_id is not None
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
    from qrs.data.instruments.calendar import session_date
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
    for row in sorted(snapshots, key=lambda r: pd.Timestamp(r["at"])):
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
                date=session_date(row["at"], instance.calendar, instance.timezone),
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
        return decision_overlays(
            records,
            deployment_id,
            caps.native_interval,
            caps.price_adjustment,
            f"{caps.feed_id}@{caps.feed_revision}",
            caps.revision,
        )

    return review_indicators(query.settings, source, read_frozen=frozen, **filters)
