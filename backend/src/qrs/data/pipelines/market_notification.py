"""看盘刷新完成后发射中立摘要，独立记录通知错误并保留市场发布事实。"""

import hashlib
import logging
from contextlib import closing
from datetime import UTC, datetime, timedelta

from qrs.config import Settings
from qrs.data.sources.benchmark import load_benchmark_catalog
from qrs.notifications import emit_notification
from qrs.notifications.reports import report_event
from qrs.notifications.settings import load_settings
from qrs.notifications.store import NotificationStore
from qrs.storage.atomic import atomic_json


def daily_key(market, session):
    """市场与交易日唯一确定正式收盘摘要。"""
    return f"market:{market}:{session}:close"


def publish_market_event(
    settings: Settings, snapshot, market_name: str, *, now=None, publication=None
) -> str:
    """仅完整且当期的收盘报告可以入箱，版本保留为证据。"""
    path = settings.storage_root / "health_probes" / f"market-{snapshot.market}.json"
    key = daily_key(snapshot.market, snapshot.session_date)
    identity = hashlib.sha256(key.encode()).hexdigest()
    database = settings.storage_root / "notifications.db"
    if database.exists():
        with closing(
            NotificationStore(database, initialize=False).connect(readonly=True)
        ) as connection:
            if connection.execute(
                "SELECT 1 FROM events WHERE event_id=?", (identity,)
            ).fetchone():
                return identity
    try:
        from qrs.data.assets.market_watch import MARKETS
        from qrs.data.pipelines.market_watch import previous_session

        market = next(
            key for key, spec in MARKETS.items() if spec.storage_key == snapshot.market
        )
        clock = now or datetime.now(UTC)
        expected = previous_session(clock, market, settings)
        units = {
            row.benchmark_id: row.quote_unit
            or ("点" if row.relationship == "index" else row.currency)
            for row in load_benchmark_catalog(
                settings, MARKETS[market].dataset
            ).benchmarks
        }
        created = datetime.fromisoformat(snapshot.generated_at)
        if (
            snapshot.session_date != expected
            or snapshot.report.completeness != "complete"
            or not created <= clock < created + timedelta(hours=24)
        ):
            raise ValueError("非当前有效窗口的完整收盘摘要")
        report = snapshot.report.model_copy(deep=True)
        report.summary = snapshot.summary
        table = report.tables[0]
        report.metrics = [
            {"label": row[0], "value": row[4]} for row in table["rows"][:4]
        ]
        report.tables.insert(
            0,
            {
                "title": "收盘与日变化",
                "columns": ["品种", "收盘", "日涨跌"],
                "rows": [
                    [
                        row[0],
                        f"{row[3]} {units[snapshot.items[index]['benchmark_id']]}",
                        row[4],
                    ]
                    for index, row in enumerate(table["rows"])
                ],
            },
        )
        notification_config = load_settings(settings.config_root / "notifications")
        report.details_url = notification_config.link(
            "market-watch?market=" + snapshot.market
        )
        event = report_event(
            report,
            key=key,
            category="market_watch",
            metadata={
                "market_name": market_name,
                "market": market.value,
                "display_timezone": notification_config.display_timezone,
                "session_date": snapshot.session_date,
                "coverage": snapshot.coverage,
                "revision": (publication or {}).get("published_revision"),
                "published_at": (publication or {}).get("finished_at"),
            },
            created_at=created,
            expires_at=created + timedelta(hours=24),
        )
        emit_notification(event, settings=settings)
        value = {"state": "healthy", "event_id": event.event_id}
    except Exception as exc:
        logging.getLogger(__name__).exception("看盘通知事件发布失败")
        value = {
            "state": "failed",
            "error_type": type(exc).__name__,
            "message": str(exc),
        }
    atomic_json(path, {**value, "updated_at": datetime.now(UTC).isoformat()})
    if value["state"] == "failed":
        raise RuntimeError("看盘已经发布，通知事件入库失败；详见独立生产者状态")
    return identity
