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
from qrs.strategy.query.market_review import candle_activity, has_intraday_observations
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
    if published.get("activity_scope") != "single":
        capabilities.reason = "该部署保持已声明的组合视图"
        return capabilities, None, published
    refs = set()
    symbols = set()
    unresolved = False
    cutoff = pd.Timestamp(published["generated_at"])
    if instance.end_exclusive is not None:
        cutoff = min(
            cutoff, pd.Timestamp(instance.end_exclusive) - pd.Timedelta(microseconds=1)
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
        else:
            unresolved = True
        if body.get("instrument_id"):
            symbols.add(body["instrument_id"].removesuffix(".SMART"))
    if unresolved or len(refs) != 1 or len(symbols) != 1:
        capabilities.reason = (
            "本代缺少唯一可核对的已消费行情版本和单资产身份，价格保持不可用"
        )
        return capabilities, None, published
    reference = next(iter(refs))
    contract, manifest = frozen_feed_contract(
        query.settings, reference, require_research=False
    )
    if (
        contract.data_kind not in {"equity_bars", "crypto_bars", "futures_bars"}
        or contract.calendar == "per_record"
    ):
        capabilities.reason = "冻结来源尚未提供可核对的单资产 OHLC 会话合同"
        return capabilities, None, published
    capabilities.instrument_id = next(iter(symbols))
    lower = max(
        pd.Timestamp(instance.started_at),
        pd.Timestamp(manifest["start"], tz=contract.timezone),
    )
    upper = min(cutoff, pd.Timestamp(manifest["end_exclusive"], tz=contract.timezone))
    if lower >= upper:
        capabilities.reason = "已消费的冻结行情版本未覆盖该部署的实际观测期间"
        return capabilities, None, published
    snapshots = unique_account_snapshots(
        [
            row
            for row in query._rows(deployment_id, "snapshots", published)
            if snapshot_available(row, cutoff.to_pydatetime())
        ]
    )
    for row in snapshots:
        if pd.Timestamp(row["at"]) < pd.Timestamp(instance.started_at):
            continue
        if not row["account"].get("positions_complete") or any(
            p.get("quantity") is None
            or (p["symbol"] != capabilities.instrument_id and float(p["quantity"]) != 0)
            for p in row["positions"]
        ):
            capabilities.reason = "账户单资产持仓范围未完整核验，保留账户组合视图"
            return capabilities, None, published
    observed = sorted(
        {
            pd.Timestamp(row["at"])
            for row in snapshots
            if pd.Timestamp(row["at"]) <= cutoff
            and row["account"].get("equity") is not None
        }
    )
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
    result = ReviewCandles.model_validate(
        feed_candles(query.settings, source, **filters)
    )
    result.activity = candle_activity(
        partial(query.activity, deployment_id, revision=published["revision"]),
        result.bars,
        deployment_id,
        str(published["revision"]),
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
