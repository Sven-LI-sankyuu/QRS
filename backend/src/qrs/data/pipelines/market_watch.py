"""按市场交易日历从已审计的日线生成不可变收盘观察与渠道报告。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from qrs.config import Settings, get_settings
from qrs.data.assets.feed_evidence import read_operation, verify_operation_inputs
from qrs.data.assets.market_watch import MARKETS, MarketWatchSnapshot, WatchMarket
from qrs.data.instruments.calendar import calendar_from
from qrs.data.sources.benchmark import load_benchmark_catalog
from qrs.io import read_json, sha256_file
from qrs.notifications.reports import (
    ReportContent,
    ReportLineChart,
    ReportLinePoint,
    refresh_report_identity,
    sample_points,
)
from qrs.storage.atomic import atomic_json, utc_now
from qrs.storage.locking import exclusive_lock


def maintenance_root(settings: Settings, market: WatchMarket) -> Path:
    """保留原 A 股心跳路径，新市场各自持锁并发布运行状态。"""
    root = settings.storage_root / "market_watch"
    return root if market == WatchMarket.CN else root / MARKETS[market].storage_key


class WatchCalendar:
    """按市场日历和有日线发布的日期定位收盘与前收。"""

    def __init__(
        self,
        market: WatchMarket,
        settings: Settings | None = None,
        *,
        first: str | None = None,
    ):
        """商品合约共用同一份有日结算的日期表，供审计和查询使用。"""
        self.market = market
        spec = MARKETS[market]
        self.calendar = (
            calendar_from(spec.calendar, first)
            if first
            else xcals.get_calendar(spec.calendar)
        )
        self.zone = ZoneInfo(spec.timezone)
        self.excluded: set[str] = set()
        if market == WatchMarket.COMMODITIES:
            entries = load_benchmark_catalog(
                settings or get_settings(), spec.dataset
            ).benchmarks
            exclusions = {frozenset(entry.known_market_closures) for entry in entries}
            if len(exclusions) != 1:
                raise ValueError("同组商品的日线发布日期必须一致")
            self.excluded.update(exclusions.pop())

    def on_or_before(self, day: pd.Timestamp) -> str:
        """返回指定日期当日或之前最近一个有收盘观察的交易日。"""
        session = self.calendar.date_to_session(day, direction="previous")
        while session.date().isoformat() in self.excluded:
            session = self.calendar.previous_session(session)
        return session.date().isoformat()

    def close(self, day: str) -> datetime:
        """返回收盘观察截止时间，商品统一在纽约 17 时收市后取日线。"""
        stamp = pd.Timestamp(day)
        if stamp.date().isoformat() != day or self.on_or_before(stamp) != day:
            raise ValueError("请求日期不是该市场的有效收盘日期")
        if self.market == WatchMarket.COMMODITIES:
            return datetime.combine(stamp.date(), time(17), self.zone).astimezone(UTC)
        return self.calendar.session_close(stamp).to_pydatetime()


def previous_session(
    now: datetime | None = None,
    market: WatchMarket = WatchMarket.CN,
    settings: Settings | None = None,
) -> str:
    """按市场日历选最近完成收盘并等待三十分钟的交易日。"""
    clock = now or datetime.now(UTC)
    if clock.tzinfo is None:
        raise ValueError("看盘时间必须含时区")
    schedule = WatchCalendar(
        market, settings, first=(clock.date() - timedelta(days=370)).isoformat()
    )
    today = pd.Timestamp(clock.astimezone(schedule.zone).date())
    day = schedule.on_or_before(today)
    if schedule.close(day) + timedelta(minutes=30) <= clock:
        return day
    return schedule.on_or_before(today - pd.Timedelta(days=1))


@read_operation
def build_market_watch(
    session: str | None = None,
    dataset_id: str | None = None,
    revision: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
    *,
    market: WatchMarket = WatchMarket.CN,
    notify: bool = False,
    persist: bool = True,
    breadth_selection=...,
    source_id: str | None = None,
) -> MarketWatchSnapshot:
    """用真实收盘与前收构建不可变观察报告，日期覆盖不足立即失败。"""
    settings = settings or get_settings()
    clock = now or datetime.now(UTC)
    if clock.tzinfo is None:
        raise ValueError("观察时间必须含时区")
    spec = MARKETS[market]
    if source_id is not None:
        from .pipeline_catalog import validate_source

        validate_source(market.value, source_id)
    dataset_id = dataset_id or spec.dataset
    session = session or previous_session(clock, market, settings)
    schedule = WatchCalendar(market, settings)
    closed = schedule.close(session)
    if closed > clock:
        raise ValueError("请求交易日尚未收盘")
    previous = schedule.on_or_before(pd.Timestamp(session) - pd.Timedelta(days=1))
    from qrs.data.pipelines.display_feeds import display_source

    source = display_source(
        settings, dataset_id, revision, source_id=source_id, pipeline_id=market.value
    )
    if source is None:
        raise ValueError("指定市场缺少已发布的标准行情版本")
    root, manifest = source
    from qrs.data.pipelines.display_feeds import display_frames

    feed_frames = display_frames(root, manifest, settings)
    items, history, charts, consumed = [], [], [], []
    for entry in manifest["files"]:
        if (
            entry["market"] != spec.storage_key
            or entry["currency"] != spec.currency
            or entry["calendar"] != spec.calendar
        ):
            raise ValueError("数据集与看盘市场、币种或交易日历不符")
        frame = feed_frames[entry["benchmark_id"]].copy()
        frame["date"] = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
        if frame.duplicated("date").any():
            raise ValueError("收盘来源含重复交易日")
        current, prior = (
            frame.loc[frame.date.eq(session)],
            frame.loc[frame.date.eq(previous)],
        )
        if len(current) != 1 or len(prior) != 1:
            raise ValueError(
                f"{entry['benchmark_id']} 缺少 {session} 收盘或 {previous} 前收，"
                "不能生成指定日期总结"
            )
        row, before = current.iloc[0], prior.iloc[0]
        trend_field = (
            "close"
            if entry["relationship"] in {"futures_series", "index"}
            else "adjclose"
        )
        change = (float(row[trend_field]) / float(before[trend_field]) - 1) * 100
        price_change = (float(row.close) / float(before.close) - 1) * 100
        items.append(
            {
                "benchmark_id": entry["benchmark_id"],
                "name": entry["name"],
                "code": entry["upstream_symbol"],
                "instrument_name": entry["instrument_name"],
                "relationship": entry["relationship"],
                **(
                    {"quote_unit": entry["quote_unit"]}
                    if entry.get("quote_unit") is not None
                    else {}
                ),
                "close": float(row.close),
                "previous_close": float(before.close),
                "change_percent": change,
                "price_change_percent": price_change,
                "high": float(row.high),
                "low": float(row.low),
                "volume": (
                    None
                    if manifest.get("contract", {}).get("field_units", {}).get("volume")
                    == "source_unverified"
                    else float(row.volume)
                ),
            }
        )
        visible = frame.loc[frame.date.le(session)].sort_values("date").tail(60)
        consumed.append(visible)
        reference = float(visible.iloc[0][trend_field])
        points = []
        for point in visible.to_dict("records"):
            at = schedule.close(point["date"]).isoformat()
            value = (float(point[trend_field]) / reference - 1) * 100
            history.append(
                {
                    "benchmark_id": entry["benchmark_id"],
                    "at": at,
                    "value": value,
                    "close": float(point["close"]),
                }
            )
            points.append(ReportLinePoint(at=at, value=float(point["close"])))
        if entry["relationship"] == "index":
            charts.append(
                ReportLineChart(
                    title=entry["name"] + "近期收盘",
                    unit=entry.get("quote_unit") or "点",
                    description="指数真实收盘点位；按上海交易日归档，时间为 UTC。"
                    if market == WatchMarket.CN
                    else "",
                    source_count=len(points),
                    points=sample_points(points),
                )
            )
    if not items:
        raise ValueError("看盘来源没有行情项目")
    indices = [row for row in items if row["relationship"] == "index"]
    proxies = [row for row in items if row["relationship"] == "investable_proxy"]
    direction = "主要指数表现分化"
    if indices and all(row["change_percent"] > 0 for row in indices):
        direction = "主要指数收涨"
    elif indices and all(row["change_percent"] < 0 for row in indices):
        direction = "主要指数收跌"
    summary = direction + "。"
    if proxies:
        best, worst = (
            max(proxies, key=lambda row: row["change_percent"]),
            min(proxies, key=lambda row: row["change_percent"]),
        )
        summary += (
            f"本组基金代理中，{best['name']} {best['change_percent']:+.2f}%，"
            f"{worst['name']} {worst['change_percent']:+.2f}%。"
        )
    coverage = [
        (
            f"覆盖 {len(indices)} 项指数及 {len(proxies)} 项基金代理，"
            "基金价格和收益保留自身口径。"
        ),
        "全市场涨跌家数、沪深人民币总成交额及行业排名：当前正式来源未覆盖。",
        "指数成交量与基金成交量不汇总为全市场成交额；基金复权收益不当作指数点位变化。",
    ]
    breadth = None
    if market == WatchMarket.CN:
        from qrs.data.query.market_breadth import market_breadth

        breadth = (
            market_breadth(settings, session)
            if breadth_selection is ...
            else breadth_selection
        )
        if breadth:
            counts = breadth["counts"]
            coverage[1] = (
                f"{breadth['scope']}：上涨 {counts['up']}、下跌 {counts['down']}、"
                f"平盘 {counts['flat']}、停牌 {counts['suspended']}、"
                f"未知 {counts['unknown']}。"
                f"采集 {breadth['collection_started_at']} 至 "
                f"{breadth['collection_finished_at']}。"
                f"{breadth['business_date_evidence']}；{breadth['membership_evidence']}。"
                "沪深总成交额及行业排名尚未覆盖。"
            )
    if market != WatchMarket.CN:
        coverage = []
    if market == WatchMarket.COMMODITIES:
        summary = (
            "、".join(
                f"{row['name']} {row['price_change_percent']:+.2f}%" for row in items
            )
            + "。"
        )
    if market == WatchMarket.CN:
        columns = ["名称", "代码", "关系", "收盘", "价格涨跌"]
        if proxies:
            columns.append("复权收益")
        report_rows = [
            [
                row["name"],
                row["code"],
                "指数" if row["relationship"] == "index" else "基金代理",
                f"{row['close']:,.4f}",
                f"{row['price_change_percent']:+.2f}%",
            ]
            + (
                [
                    f"{row['change_percent']:+.2f}%"
                    if row["relationship"] == "investable_proxy"
                    else "-"
                ]
                if proxies
                else []
            )
            for row in items
        ]
    else:
        columns = ["名称", "代码", "单位", "收盘", "价格涨跌"]
        report_rows = [
            [
                row["name"],
                row["code"],
                row["quote_unit"],
                f"{row['close']:,.4f}",
                f"{row['price_change_percent']:+.2f}%",
            ]
            for row in items
        ]
    from qrs.data.assets.feed_batches import selection_revision

    identity_manifest = manifest
    identity_sha = manifest["manifest_sha256"]
    origin = selection_revision(manifest, pd.concat(consumed, ignore_index=True))
    if origin != manifest["revision"]:
        from qrs.data.assets.feed_evidence import feed_manifest
        from qrs.data.assets.feed_index import feed_version
        from qrs.data.assets.index import ReadonlyDataIndex

        row = feed_version(ReadonlyDataIndex(settings), manifest["feed_id"], origin)
        identity_manifest = feed_manifest(row)
        identity_sha = row["manifest_sha256"]
    source = {
        "source_id": manifest["source_id"],
        "upstream_source_id": manifest["upstream_source_id"],
        "dataset_id": manifest.get("feed_id", dataset_id),
        "revision": identity_manifest["revision"],
        "manifest_sha256": identity_sha,
        "collected_at": identity_manifest["created_at"],
    }
    report = ReportContent(
        report_id=hashlib.sha256(
            f"market:{session}:{source['manifest_sha256']}".encode()
        ).hexdigest()[:32],
        kind="market_close",
        session_date=session,
        as_of=closed.isoformat(),
        title=f"{session} · {spec.title}",
        summary=summary + " ".join(coverage),
        completeness="complete",
        source_sequence=0,
        source_digest=source["manifest_sha256"],
        source_refs=[source],
        metrics=[
            {"label": "所属交易日", "value": session},
            {"label": "比较的前一交易日", "value": previous},
            {"label": "正式来源版本", "value": source["revision"]},
        ],
        tables=[{"title": "收盘与日变化", "columns": columns, "rows": report_rows}],
        line_charts=charts,
    )
    if breadth:
        report.source_refs.append(
            {key: breadth[key] for key in ("reference", "batch_id", "audit_sha256")}
        )
    refresh_report_identity(report)
    snapshot = MarketWatchSnapshot(
        market=spec.storage_key,
        session_date=session,
        previous_session=previous,
        generated_at=utc_now(),
        source=source,
        summary=summary,
        coverage=coverage,
        items=items,
        history=history,
        report=report,
    )
    if notify and not persist:
        raise ValueError("只读看盘构建不能发射通知")
    if persist:
        directory = settings.storage_root / "market_watch" / spec.storage_key
        if dataset_id != spec.dataset:
            directory /= dataset_id
        directory /= session
        with exclusive_lock(maintenance_root(settings, market) / "build.lock"):
            verify_operation_inputs()
            path = directory / (report.report_id + ".json")
            if path.exists():
                previous_snapshot = MarketWatchSnapshot.model_validate(read_json(path))
                if previous_snapshot.model_dump(
                    exclude={"generated_at"}
                ) != snapshot.model_dump(exclude={"generated_at"}):
                    raise ValueError("同一收盘报告身份出现不同数据")
                snapshot = previous_snapshot
            else:
                atomic_json(path, snapshot.model_dump(mode="json"))
            atomic_json(
                directory / "latest.json",
                {"file": path.name, "sha256": sha256_file(path)},
            )
    from qrs.data.pipelines.market_notification import publish_market_event

    if notify:
        publish_market_event(settings, snapshot, spec.title)
    return snapshot
