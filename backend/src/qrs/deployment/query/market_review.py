"""在固定部署观察代读取已消费的同源行情引用及原始账户权益，不接触券商。"""

from functools import partial

import numpy as np
import pandas as pd

from qrs.brokers.accounts.account_snapshots import (
    snapshot_available,
    unique_account_snapshots,
)
from qrs.data.instruments.calendar import session_dates
from qrs.data.query.candles import (
    INTERVALS,
    feed_candles,
    interval_seconds,
    session_segments,
)
from qrs.strategy.query.market_review import (
    candle_activity,
    select_instrument,
)
from qrs.strategy.query.review_models import (
    ReviewCandles,
    ReviewEquity,
    ReviewEquityPoint,
)

from .review_index import indexed_review_source, review_observation


def deployment_review_source(query, deployment_id, revision=None):
    """从固定观察的已发布索引读取来源，浏览请求不回放分钟日志。"""
    return indexed_review_source(
        query, deployment_id, review_observation(query, deployment_id, revision)
    )


def deployment_review_candles(query, deployment_id, revision=None, **filters):
    """行情和复盘活动绑定同一观察代及获知截止。"""
    capabilities, source, published = deployment_review_source(
        query, deployment_id, revision
    )
    if source is None:
        raise ValueError(capabilities.reason)
    source = select_instrument(source, filters.pop("instrument_id", None))
    source = source["read_price_source"](source["instrument_id"], filters["interval"])
    result = ReviewCandles.model_validate(
        feed_candles(query.settings, source, **filters)
    )
    # 在关联全部决策与成交之后、分页之前选中标的，避免逐页重读整账户。
    result.activity = candle_activity(
        partial(
            query.activity,
            deployment_id,
            revision=published["revision"],
            instrument_id=source["instrument_id"],
            review_symbols=frozenset(capabilities.symbols),
        ),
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


def _period_ends(timestamps, instance, interval):
    """返回各周期最后一个实际快照的下标。会话内沿用行情分段，场外独立分桶。"""
    if interval not in INTERVALS:
        raise ValueError("账户复盘周期无效")
    if not timestamps:
        return []
    days = session_dates(timestamps, instance.calendar, instance.timezone)
    if interval == "1d":
        return list({day: index for index, day in enumerate(days)}.values())
    times = pd.to_datetime(timestamps, format="mixed", utc=True)
    step = pd.Timedelta(seconds=interval_seconds(interval))
    # 段边界单独切开，避免盘后更新覆盖收盘点，或将午休前后放进同一根柱。
    ends = []

    def collect(left, right, anchor):
        """右闭周期仅取末次观测，保留原时刻和缺测状态。"""
        if left >= right:
            return
        slots = (times[left:right] - anchor).ceil(step)
        ends.extend(left + np.flatnonzero(~slots.duplicated(keep="last")))

    cursor = 0
    midnight = times[0].normalize()
    for _, opened, closed in session_segments(instance, days[0], days[-1]):
        left, right = times.searchsorted([opened, closed], side="right")
        collect(cursor, left, midnight)
        collect(left, right, opened)
        cursor = right
    collect(cursor, len(times), midnight)
    return ends


def deployment_review_equity(
    query,
    deployment_id,
    revision=None,
    resolution="intraday",
    start=None,
    end=None,
    limit=5000,
    interval=None,
):
    """在原资金流核验后的完整路径上统计，再保留真实观测，账户金额不充当收益。"""
    if resolution not in {"day", "intraday"} or not 4 <= limit <= 10000:
        raise ValueError("权益粒度或返回上限无效")
    if interval and (interval == "1d") != (resolution == "day"):
        raise ValueError("账户复盘周期与权益粒度不一致")
    if any(value and pd.Timestamp(value).tzinfo is None for value in (start, end)):
        raise ValueError("权益窗口须包含时区")
    published = review_observation(query, deployment_id, revision)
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
        # 日终端点已经在绩效结果内，复用同一代的完整核算，不再构造全部日内点。
        include_observation_points=resolution == "intraday",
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
    display = points
    if interval and resolution == "intraday":
        offset = int(bool(prior))
        indices = _period_ends([p.at for p in points[offset:]], instance, interval)
        display = points[:offset]
        previous = 0 if prior else None
        for index in indices:
            current = int(index) + offset
            point = points[current]
            before = selected[previous].get("pnl") if previous is not None else None
            after = selected[current].get("pnl")
            point.pnl = (
                after - before if after is not None and before is not None else None
            )
            display.append(point)
            previous = current
    sampled = _review_sample(display, daily if resolution == "intraday" else [], limit)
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


def deployment_review_positions(
    query, deployment_id, revision=None, interval=None, **filters
):
    """读取已发布且在截止前获知的逐时完整实仓，沿用账户风险权重。"""
    from qrs.brokers.accounts.futures_economics import position_risk_weight
    from qrs.strategy.query.review_positions import project_positions

    published = review_observation(query, deployment_id, revision)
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
    # 明细始终按原时刻回查。绘图先选端点，避免为被舍去的数万条记录展开逐标的权重。
    if interval and not filters.get("at"):
        indices = _period_ends([row["at"] for row in snapshots], instance, interval)
        snapshots = [snapshots[i] for i in indices]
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

    if source is not None:
        instrument = select_instrument(source, filters.get("instrument_id"))[
            "instrument_id"
        ]
        source = source["read_price_source"](instrument, filters["interval"])
        if (
            filters["interval"] == "1d"
            and caps.daily_reference
            and filters["kind"] == "strategy"
        ):
            raise ValueError("市场日线不属于策略当时消费的行情，无法叠加策略指标")
    return review_indicators(query.settings, source, read_frozen=frozen, **filters)
