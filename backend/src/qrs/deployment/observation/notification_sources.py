"""从标准账户库及已登记官方来源读取通知事实，不连接券商或创建交易状态。"""

import sqlite3
from contextlib import closing
from datetime import datetime

from qrs.brokers.contracts import BrokerStatementEntry

from .broker_observation import account_database


def broker_entries(settings, instance, cursor: int) -> list[tuple[int, dict, str]]:
    """按追加序号读取标准流水；历史与新来源使用同一权威成交身份。"""
    path = account_database(settings, instance)
    if not path.is_file():
        return []
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='broker_statement_entries'"
        ).fetchone():
            return []
        db.execute("BEGIN")
        has_risk = db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='broker_risk_receipts'"
        ).fetchone()
        if has_risk:
            rows = db.execute(
                "SELECT s.rowid,s.body,s.recorded_at,"
                "json_extract(r.body,'$.quote_currency') "
                "FROM broker_statement_entries s LEFT JOIN broker_risk_receipts r "
                "ON r.client_id=json_extract(s.body,'$.client_order_id') "
                "WHERE s.rowid>? ORDER BY s.rowid LIMIT 1000",
                (cursor,),
            ).fetchall()
        else:
            rows = [
                (*row, None)
                for row in db.execute(
                    "SELECT rowid,body,recorded_at FROM broker_statement_entries "
                    "WHERE rowid>? ORDER BY rowid LIMIT 1000",
                    (cursor,),
                )
            ]
        from qrs.brokers.accounts.evidence import exists

        windows = {}
        if exists(db):
            for _, body, _, _ in rows:
                key = BrokerStatementEntry.model_validate_json(body).entry_id
                lo, hi = db.execute(
                    "SELECT MIN(moment),MAX(moment) FROM execution_sources WHERE "
                    "identity=?",
                    (key,),
                ).fetchone()
                if lo and lo != hi:
                    windows[key] = [lo, hi]
    result = []
    for sequence, body, recorded, price_currency in rows:
        entry = BrokerStatementEntry.model_validate_json(body)
        if not recorded or datetime.fromisoformat(recorded).tzinfo is None:
            raise ValueError("标准流水缺少带时区的首次取得时刻")
        value = entry.model_dump(mode="json")
        value.update(
            price_currency=price_currency,
            price_currency_source="broker_risk_receipt:" + entry.client_order_id
            if price_currency
            else None,
        )
        if entry.entry_id in windows:
            value["time_candidates"] = windows[entry.entry_id]
        result.append((sequence, value, recorded))
    return result


def statement_entries(settings, instance, published: dict, consumed: list[str]):
    """只解释新登记原件，返回标准日级成交并保留时刻精度未知。"""
    from .statement_sources import load_activity, performance_facts

    sources = published.get("statement_sources", [])
    fresh = [row for row in sources if row["sha256"] not in consumed]
    if not fresh:
        return [], []
    # 合并解析先核验重叠原件，再以已标准化成交的来源定位接收时刻。
    load_activity(settings, instance, sources)
    _, fills = performance_facts(settings, instance, sources)
    received = {row["sha256"]: row["received_at"] for row in fresh}
    rows = []
    for fill in fills:
        digest = fill.source_ref.split("/")[0]
        if digest not in received:
            continue
        rows.append(
            (
                dict(
                    entry_id="ibkr-execution:" + fill.execution_id,
                    kind="fill",
                    symbol=fill.instrument,
                    quantity=str(
                        fill.quantity if fill.side == "buy" else -fill.quantity
                    ),
                    price=str(fill.price),
                    price_currency=fill.currency,
                    price_currency_source=fill.source_ref,
                    commission_currency=fill.fee_currency,
                    currency=fill.currency,
                    commission=str(fill.commission),
                    notional=None,
                    occurred_at=None,
                    trade_date=fill.day.isoformat(),
                    source=fill.source_ref,
                ),
                received[digest],
            )
        )
    return rows, [row["sha256"] for row in fresh]
