"""为已停单的纽约股票模拟部署核对休市证据。只追加独立证明，保留原逐笔报表。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from qrs.brokers.adapters.ibkr.execution_history import (
    coverage,
    linked_fills,
    report_spans,
)
from qrs.brokers.adapters.ibkr.market_closure import (
    EASTERN,
    closure_end,
    digest,
    facts,
    verified_spans,
)
from qrs.brokers.contracts import BrokerOrderStatus
from qrs.brokers.orders.identity import OrderBook
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import read_json
from qrs.storage.event_journal import EventJournal, StoredTradingEvent

from .broker_observation import account_database


def _journals(root, deployment, active, start, end):
    """检查全部发布的序号与摘要链接，逐条验证提交及休市事件的原始正文。"""
    tips, requests = {}, {}
    settled: dict[str, BrokerOrderStatus] = {}
    for path in sorted((root / "journals").iterdir()):
        if not path.is_dir():
            continue
        identity = JournalIdentity.model_validate(read_json(path / "run.json"))
        if (
            identity.deployment_id != deployment
            or identity.release_id != path.name
            or path.is_symlink()
        ):
            raise ValueError("账户事件日志不属于当前部署或发布")
        journal = EventJournal(identity, path, readonly=True)
        previous = None
        count = 0
        with closing(
            sqlite3.connect(journal.database_path.as_uri() + "?mode=ro", uri=True)
        ) as db:
            for seq, kind, stamp, parent, key in db.execute(
                "SELECT sequence,kind,recorded_at,previous_digest,digest "
                "FROM events ORDER BY sequence"
            ):
                if seq != count + 1 or previous != parent or len(key) != 64:
                    raise ValueError("发布事件日志不连续")
                at = datetime.fromisoformat(stamp)
                during = start <= at < end
                submission = kind in {"engineering_order_request", "vnpy_submission"}
                handoff = kind == "settled_release_handoff" and at < start
                if during or submission or handoff:
                    (event,) = journal.read_batch(seq - 1, parent, limit=1)
                    if event.digest != key or event.recorded_at != at:
                        raise ValueError("读取期间订单日志发生变化")
                    if during and kind not in {
                        "shutdown_repair",
                        "vnpy_shutdown",
                        "vnpy_checkpoint",
                    }:
                        raise ValueError("休市期间存在未核清的发布事件")
                    if submission:
                        req = (
                            event.payload
                            if kind == "engineering_order_request"
                            else event.payload["request"]
                        )
                        client = req["client_order_id"]
                        if client in requests:
                            raise ValueError("提交日志重复")
                        requests[client] = (req, at)
                    if handoff:
                        _prior_settlement(settled, event, path.name)
                count, previous = seq, key
        if not count:
            raise ValueError("发布事件日志为空")
        tips[path.name] = [count, previous]
    if active not in tips:
        raise ValueError("缺少活动发布的订单日志")
    return tips, requests, settled


def _prior_settlement(
    settled: dict[str, BrokerOrderStatus], event: StoredTradingEvent, release: str
) -> None:
    """已结清的人工原单可由休市前的交接原件证明时点，仍须另核逐笔或撤单。"""
    proof = event.payload
    if (
        proof.get("to_release") != release
        or proof.get("authorization") != "halted"
        or proof.get("strategy_state") != "settled"
        or proof.get("baseline") != "preserved"
        or datetime.fromisoformat(proof["verified_at"]) > event.recorded_at
    ):
        return
    for raw in proof["terminal_orders"].values():
        order = BrokerOrderStatus.model_validate(raw)
        if order.state not in {"filled", "canceled"}:
            continue
        client = order.request.client_order_id
        previous = settled.setdefault(client, order)
        if (
            previous.order_id,
            previous.request,
            previous.state,
            previous.filled_quantity,
        ) != (order.order_id, order.request, order.state, order.filled_quantity):
            raise ValueError("休市前交接回执的原票条款或终态冲突")


def _tickets(history, db, requests, start, end, settled, protection):
    """将没有券商时间的提交反查到原始下单日志，并确认未留在途原票。"""
    book = OrderBook(db)
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='broker_manual_actions'"
    ).fetchone():
        for client, at, raw in db.execute(
            "SELECT m.client_id,m.at,m.request FROM broker_manual_actions m "
            "JOIN broker_submissions s ON m.client_id=s.client_id"
        ):
            if client in requests:
                raise ValueError("人工指令与策略日志重复认领原单")
            requests[client] = (json.loads(raw), datetime.fromisoformat(at))
    for client, raw, response in db.execute(
        "SELECT client_id,request,result FROM broker_submissions ORDER BY rowid"
    ):
        if not response:
            raise ValueError("未决提交或订单日志缺失")
        if client not in requests:
            prior = settled.get(client)
            if (
                not prior
                or book.actions[client].order_id != prior.order_id
                or prior.request != book.actions[client].request
            ):
                raise ValueError("缺少提交日志或休市前的结清原件")
            final = history.completed_fill(
                prior.order_id, prior.request
            ) or history.completed_cancellation(prior.order_id, prior.request)
            if (
                not final
                or final.state != prior.state
                or final.filled_quantity != prior.filled_quantity
            ):
                raise ValueError("结清原件缺少一致的成交或撤单证据")
            continue
        req, at = requests.pop(client)
        if req != json.loads(raw) or start <= at < end:
            raise ValueError("原始提交与订单日志不一致")

    if requests:
        raise ValueError("存在未对上账户原票的提交日志")
    keys = {book.cancellation(db, root)[0] for root in book.current}
    if any(
        key not in keys
        for (key,) in db.execute("SELECT order_id FROM broker_cancellations")
    ):
        raise ValueError("撤单没有对应原票")
    protected = set()
    for raw in protection.values():
        actual = BrokerOrderStatus.model_validate(raw)
        req = actual.request
        root = book.resolve(actual.order_id, client=req.client_order_id)
        saved = book.current[root]
        if (
            saved.order_id != actual.order_id
            or saved.state != "open"
            or saved.filled_quantity
            or not saved.request.persistent_protection
            or saved.request.condition is not None
            or any(
                getattr(req, k) != getattr(saved.request, k)
                for k in (
                    "client_order_id",
                    "symbol",
                    "side",
                    "order_type",
                    "quantity",
                    "time_in_force",
                    "stop_price",
                    "limit_price",
                )
            )
            or book.cancellation(db, root)[1] is not None
            or any(book.fills(linked_fills(db), root))
        ):
            raise ValueError("跨休市止损未能按原票核实")
        protected.add(root)
    for root, receipt in book.current.items():
        if root in protected:
            continue
        ticket = receipt.order_id
        if receipt.state in {"open", "partially_filled"} and not (
            history.completed_fill(ticket, receipt.request)
            or history.completed_cancellation(ticket, receipt.request)
        ):
            raise ValueError("历史订单终态未核实")


def certify_closures(settings, instance, history, since, now):
    """调用方持有账户写锁。只在显式选择的模拟部署核验首个缺口，不跨越缺失交易日。"""
    database = account_database(settings, instance)
    zone = history.zone.key
    if (
        instance.environment != "paper"
        or instance.calendar != "XNYS"
        or instance.timezone != EASTERN.key
        or zone not in {"US/Eastern", EASTERN.key}
        or history.database != database
        or history.adapter.config.environment != "paper"
        or history.adapter.config.account_digest != instance.account_digest
        or history.adapter.allow_orders
        or since.tzinfo is None
        or now.tzinfo is None
    ):
        raise ValueError("休市核验要求同账户纽约股票模拟盘和只读连接")
    root = settings.storage_root / "deployments" / instance.deployment_id
    midnight = (
        now.astimezone(EASTERN)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    with closing(sqlite3.connect(database)) as db, db:
        rows = db.execute(
            "SELECT start,end,zone FROM ibkr_execution_reports ORDER BY start"
        ).fetchall()
        if not rows:
            return []
        if any(r[2] != zone for r in rows):
            raise ValueError("缺少同一时区的已结日逐笔报表")
        reports = report_spans(db)
        spans = verified_spans(db, instance.account_digest, zone, now)
        while True:
            start, limit = coverage(sorted(reports + spans), since, midnight)
            if start >= limit or not any(
                datetime.fromisoformat(b) == start for _, b in reports
            ):
                break
            end = closure_end(start, limit, reported=True)
            if not end:
                break
            sender = db.execute(
                "SELECT deployment,journal FROM active_sender WHERE id=1"
            ).fetchone()
            if not sender or sender[0] != instance.deployment_id:
                raise ValueError("无法确认原账户发送者")
            tips, requests, settled = _journals(
                root, instance.deployment_id, sender[1], start, end
            )
            with db:
                db.execute("BEGIN IMMEDIATE")
                if (
                    read_json(root / "control.json")["state"] != "paused"
                    or db.execute(
                        "SELECT json_extract(body,'$.state') "
                        "FROM deployment_kill_switches "
                        "WHERE scope='account'"
                    ).fetchone()
                    != ("halted",)
                    or db.execute(
                        "SELECT deployment,journal FROM active_sender WHERE id=1"
                    ).fetchone()
                    != sender
                ):
                    raise PermissionError("签收休市证明要求原账户暂停且停单")
                through = {
                    table: db.execute(
                        f"SELECT coalesce(max(rowid),0) FROM {table}"
                    ).fetchone()[0]
                    for table in ("broker_submissions", "broker_cancellations")
                }
                evidence = facts(db, instance.account_digest, start, end, now, through)
                _tickets(
                    history,
                    db,
                    requests,
                    start,
                    end,
                    settled,
                    evidence["snapshots"].get("protection", {}),
                )
                proof = dict(
                    start=start.isoformat(),
                    end=end.isoformat(),
                    zone=zone,
                    environment=instance.environment,
                    calendar=instance.calendar,
                    account=instance.account_digest,
                    deployment=instance.deployment_id,
                    journals=tips,
                    through=through,
                    facts=evidence,
                    checked_at=now.isoformat(),
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS ibkr_market_closures "
                    "(start TEXT PRIMARY KEY, body TEXT NOT NULL, sha256 TEXT NOT NULL)"
                )
                db.execute(
                    "INSERT INTO ibkr_market_closures VALUES (?,?,?)",
                    (proof["start"], json.dumps(proof, sort_keys=True), digest(proof)),
                )
            spans.append((proof["start"], proof["end"]))
        return spans
