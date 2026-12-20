"""核对模拟股票账户休市期间的停单和账户事实，独立保存与复验休市证明。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from qrs.brokers.contracts import (
    BrokerAccountSnapshot,
    BrokerOrderStatus,
    BrokerPosition,
    BrokerStatementEntry,
)
from qrs.brokers.risk.stop import KillSwitchState

EASTERN = ZoneInfo("America/New_York")


def digest(value):
    """绑定证据原件及顺序，避免在查询结果公开账户内容。"""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def closure_end(start, boundary):
    """只从当地零时起算完整休市日。遇到任何交易日或尚未结束的休市即停止。"""
    import exchange_calendars as calendars

    local = start.astimezone(EASTERN)
    calendar = calendars.get_calendar("XNYS")
    if local.time() != time.min or calendar.is_session(local.date()):
        return None
    if not calendar.is_session(local.date() - timedelta(days=1)):
        return None
    while not calendar.is_session(local.date()):
        local += timedelta(days=1)
        if local > boundary:
            return None
    return local.astimezone(UTC)


def _halt(db, start, end):
    """整段停单必须有连续的控制记录，期间短暂恢复后再次停单也拒绝。"""
    events = []
    anchor = None
    previous = None
    for sequence, raw in db.execute(
        "SELECT sequence,body FROM deployment_kill_switch_events ORDER BY sequence"
    ):
        state = KillSwitchState.model_validate_json(raw)
        at = state.triggered_at if state.state == "halted" else state.resumed_at
        if (
            not at
            or sequence != len(events) + 1
            or (previous and at < previous)
            or start < at < end
        ):
            raise ValueError("休市期间停单记录不连续")
        if at <= start:
            anchor = state
            anchor_sequence = sequence
        events.append(raw)
        previous = at
    latest = db.execute(
        "SELECT body FROM deployment_kill_switches WHERE scope='account'"
    ).fetchone()
    if not events or latest != (events[-1],):
        raise ValueError("停单审计或当前开关缺失")
    if anchor is None or anchor.state != "halted":
        raise ValueError("休市起点没有停单证据")
    return dict(
        at=anchor.triggered_at.isoformat(), sha256=digest(events[:anchor_sequence])
    )


def _snapshot(at, body, account):
    """仅比较币种原额与原始持仓，排除汇率、报价及市值变动。"""
    value = json.loads(body)
    balance = BrokerAccountSnapshot.model_validate(value["account"])
    cash = balance.cash_by_currency
    if (
        balance.account_id != account
        or balance.observed_at != datetime.fromisoformat(at)
        or value["positions_complete"] is not True
        or value["open_orders"] != []
        or not cash
        or balance.currency not in cash
        or not all(k and v.is_finite() for k, v in cash.items())
    ):
        raise ValueError("休市快照缺少原币现金、完整持仓或存在挂单")
    positions = {}
    for row in value["positions"]:
        p = BrokerPosition.model_validate(row)
        if (
            not p.position_id
            or p.position_id in positions
            or not p.quantity.is_finite()
        ):
            raise ValueError("休市持仓身份不完整")
        positions[p.position_id] = (p.symbol, p.quantity, p.average_price)
    return balance.account_mode, balance.currency, cash, positions


def _observations(db, start, end, account, now):
    """取相邻交易日的最近两端及中间全部快照，任一变化均拒绝。"""
    a, b = start.isoformat(), end.isoformat()
    before = db.execute(
        "SELECT at,body FROM broker_observations WHERE at<? ORDER BY at DESC LIMIT 1",
        (a,),
    ).fetchone()
    after = db.execute(
        "SELECT at,body FROM broker_observations WHERE at>=? ORDER BY at LIMIT 1", (b,)
    ).fetchone()
    if not before or not after:
        raise ValueError("休市前后缺少整户观察")
    first, last = (datetime.fromisoformat(row[0]) for row in (before, after))
    if (
        first.astimezone(EASTERN).date()
        != start.astimezone(EASTERN).date() - timedelta(days=1)
        or not first < start <= end <= last <= now
        or last.astimezone(EASTERN).date() != end.astimezone(EASTERN).date()
    ):
        raise ValueError("休市两端快照不属于相邻交易日")
    baseline = _snapshot(*before, account)
    rows = db.execute(
        "SELECT at,body FROM broker_observations WHERE at>=? AND at<=? ORDER BY at",
        (before[0], after[0]),
    ).fetchall()
    if any(_snapshot(*row, account) != baseline for row in rows):
        raise ValueError("休市前后持仓或原币现金不一致")
    return dict(before=before[0], after=after[0], count=len(rows), sha256=digest(rows))


def _orders(db, start, end, through):
    """检查提交、撤单和逐笔原件。历史证据签收后到达的冲突同样阻断。"""
    rows = []
    for table, fields in (
        ("broker_submissions", "client_id,request,result"),
        ("broker_cancellations", "order_id,requested_at,result"),
    ):
        for seq, key, raw, response in db.execute(
            f"SELECT rowid,{fields} FROM {table} ORDER BY rowid"
        ):
            if not response:
                raise ValueError("账户存在未决提交或撤单")
            if table == "broker_submissions":
                order = BrokerOrderStatus.model_validate_json(response)
                if order.request.client_order_id != key or order.request.model_dump(
                    mode="json"
                ) != json.loads(raw):
                    raise ValueError("历史原票身份不匹配")
                times = [order.submitted_at]
            else:
                result = json.loads(response)
                times = [datetime.fromisoformat(raw)]
                if result.get("broker_at"):
                    times.append(datetime.fromisoformat(result["broker_at"]))
            if any(
                t is not None and (t.tzinfo is None or start <= t < end) for t in times
            ):
                raise ValueError("休市期间有提交或撤单")
            if seq <= through[table]:
                rows.append((table, seq, key, raw, response))
    for (body,) in db.execute("SELECT body FROM broker_statement_entries"):
        if start <= BrokerStatementEntry.model_validate_json(body).occurred_at < end:
            raise ValueError("休市期间存在成交、费用或账户流水")
    return digest(rows)


def facts(db, account, start, end, now, through):
    """签收与后续读取共用相同的财务事实校验。"""
    if closure_end(start, now) != end:
        raise ValueError("仅完整已结束的纽约证券交易所休市区间可核验")
    return dict(
        halted=_halt(db, start, end),
        snapshots=_observations(db, start, end, account, now),
        orders=_orders(db, start, end, through),
    )


def _verify_anchors(db, proof):
    """每次读取复查原始日志锚点，检查是否出现回填到休市区间的事件。"""
    deployment = proof["deployment"]
    if Path(deployment).name != deployment or deployment in {"", ".", ".."}:
        raise ValueError("休市部署身份错误")
    database = Path(db.execute("PRAGMA database_list").fetchone()[2])
    if database.parts[-4:] != (
        "broker_trading",
        "paper",
        proof["account"],
        "state.sqlite3",
    ):
        raise ValueError("休市证明与账户库路径不匹配")
    root = database.parents[3] / "deployments" / deployment
    for name, (count, tip) in proof["journals"].items():
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError("休市日志身份错误")
        path = root / "journals" / name / "events.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as events:
            anchor = events.execute(
                "SELECT digest FROM events WHERE sequence=?", (count,)
            ).fetchone()
            added = events.execute(
                "SELECT 1 FROM events WHERE sequence>? "
                "AND julianday(recorded_at)>=julianday(?) "
                "AND julianday(recorded_at)<julianday(?) LIMIT 1",
                (count, proof["start"], proof["end"]),
            ).fetchone()
            if anchor != (tip,) or added:
                raise ValueError("休市日志缺失、被改动或发生回填")


def verified_spans(db, account, zone, now):
    """只接受当前模拟账户已单独签收且证据仍一致的休市证明。"""
    if (
        not account
        or zone not in {"US/Eastern", "America/New_York"}
        or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='ibkr_market_closures'"
        ).fetchone()
    ):
        return []
    spans = []
    for left, raw, checksum in db.execute(
        "SELECT start,body,sha256 FROM ibkr_market_closures ORDER BY start"
    ):
        proof = json.loads(raw)
        if (
            digest(proof) != checksum
            or proof["start"] != left
            or proof["account"] != account
            or proof["zone"] != zone
            or proof["calendar"] != "XNYS"
            or proof["environment"] != "paper"
            or not proof["journals"]
        ):
            raise ValueError("休市证明账户、日历或摘要不匹配")
        start, end = map(datetime.fromisoformat, (proof["start"], proof["end"]))
        if datetime.fromisoformat(proof["checked_at"]) > now:
            continue
        _verify_anchors(db, proof)
        if proof["facts"] != facts(db, account, start, end, now, proof["through"]):
            raise ValueError("休市证明与现有记录不一致")
        spans.append((proof["start"], proof["end"]))
    return spans
