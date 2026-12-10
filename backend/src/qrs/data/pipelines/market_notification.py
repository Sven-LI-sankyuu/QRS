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


def publish_market_event(settings: Settings, snapshot, market_name: str) -> None:
    """以报告摘要作稳定去重键，过期市场快照进入发件箱后准确过期。"""
    path = settings.storage_root / "health_probes" / f"market-{snapshot.market}.json"
    identity = hashlib.sha256(
        ("market:" + snapshot.report.report_id).encode()
    ).hexdigest()
    database = settings.storage_root / "notifications.db"
    if database.exists():
        with closing(
            NotificationStore(database, initialize=False).connect(readonly=True)
        ) as connection:
            if connection.execute(
                "SELECT 1 FROM events WHERE event_id=?", (identity,)
            ).fetchone():
                return
    try:
        from qrs.data.assets.market_watch import MARKETS
        from qrs.data.pipelines.market_watch import previous_session

        market = next(
            key for key, spec in MARKETS.items() if spec.storage_key == snapshot.market
        )
        clock = datetime.now(UTC)
        expected = previous_session(clock, market, settings)
        units = {
            row.benchmark_id: row.quote_unit
            or ("点" if row.relationship == "index" else row.currency)
            for row in load_benchmark_catalog(
                settings, MARKETS[market].dataset
            ).benchmarks
        }
        stale = snapshot.session_date < expected
        created = datetime.fromisoformat(snapshot.generated_at)
        report = snapshot.report.model_copy(deep=True)
        report.summary = snapshot.summary
        if stale:
            report.summary = (
                f"行情滞后，最近已发布交易日为 {snapshot.session_date}。"
                + report.summary
            )
            report.completeness = "incomplete"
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
            key="market:" + report.report_id,
            category="market_watch",
            metadata={
                "market_name": market_name,
                "display_timezone": notification_config.display_timezone,
                "session_date": snapshot.session_date,
                "coverage": snapshot.coverage,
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
