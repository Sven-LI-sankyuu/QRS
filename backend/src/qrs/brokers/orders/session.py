"""由明确的账户、时钟和授权函数驱动订单校验、幂等提交及账户风险控制。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal

from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus, HistoryClockGap
from qrs.brokers.risk.limits import check_broker_order
from qrs.storage.locking import exclusive_lock


class AccountOrderSession:
    """每笔订单在账户锁内读取最新事实，未知提交保留原身份等待核对。"""

    def __init__(self, broker, *, clock, limits, kill_switch, timezone, authorize):
        """绑定账户依赖，授权函数在每次实际发送前执行。"""
        self.armed = False
        self.shutdown_only = False
        self.broker = broker
        self.clock = clock
        self.limits = limits
        self.timezone = timezone
        self.kill_switch = kill_switch
        self.database = kill_switch.database
        self.authorize = authorize
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_submissions "
                "(client_id TEXT PRIMARY KEY, request TEXT NOT NULL, result TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_risk_baseline "
                "(id INTEGER PRIMARY KEY, body TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_risk_receipts "
                "(client_id TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_cancellations "
                "(order_id TEXT PRIMARY KEY, requested_at TEXT NOT NULL, result TEXT)"
            )

    def check_account_risk(self, snapshot):
        """日内基线、历史峰值及连续拒单跨会话保留。"""
        limits = self.limits
        if (
            hasattr(self.broker, "margin_status")
            and self.broker.margin_status()["breached"]
        ):
            self.kill_switch.halt("maintenance_margin_breach", "maintenance_margin")
        day = snapshot.observed_at.astimezone(self.timezone).date().isoformat()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT body FROM broker_risk_baseline WHERE id=1"
            ).fetchone()
            baseline = (
                json.loads(row[0])
                if row
                else dict(
                    day=day,
                    start=str(snapshot.equity),
                    peak=str(snapshot.equity),
                    rejects=0,
                )
            )
            if baseline["day"] != day:
                baseline.update(day=day, start=str(snapshot.equity))
            baseline["peak"] = str(max(Decimal(baseline["peak"]), snapshot.equity))
            db.execute(
                "INSERT OR REPLACE INTO broker_risk_baseline VALUES (1,?)",
                (json.dumps(baseline),),
            )
        start, peak = Decimal(baseline["start"]), Decimal(baseline["peak"])
        if min(start, peak) <= 0:
            raise ValueError("账户权益基数必须为正数")
        if (start - snapshot.equity) / start >= Decimal(
            str(limits.max_daily_loss_fraction)
        ):
            self.kill_switch.halt("max_account_daily_loss", "daily_loss_limit")
        elif (peak - snapshot.equity) / peak >= Decimal(
            str(limits.max_drawdown_fraction)
        ):
            self.kill_switch.halt("max_account_drawdown", "max_drawdown")

    def submit_order(
        self, request: BrokerOrderRequest, *, allow_halted_reduction=False
    ):
        """发送前再次读取账户、行情及锁；所有超限整单拒绝。"""
        with exclusive_lock(self.database.with_suffix(".submission.lock"), wait=False):
            request_json = request.model_dump_json()
            with closing(sqlite3.connect(self.database)) as db:
                previous = db.execute(
                    "SELECT request,result FROM broker_submissions WHERE client_id=?",
                    (request.client_order_id,),
                ).fetchone()
                unresolved = db.execute(
                    "SELECT 1 FROM broker_submissions WHERE result IS NULL LIMIT 1"
                ).fetchone()
                unresolved_cancel = db.execute(
                    "SELECT 1 FROM broker_cancellations WHERE result IS NULL LIMIT 1"
                ).fetchone()
            if previous:
                if previous[0] != request_json:
                    raise ValueError("client_order_identity_conflict")
                if previous[1] is None:
                    raise PermissionError(
                        "submission_outcome_unknown_requires_reconciliation"
                    )
                return BrokerOrderStatus.model_validate_json(previous[1])
            if unresolved:
                raise PermissionError(
                    "submission_outcome_unknown_requires_reconciliation"
                )
            if unresolved_cancel:
                raise PermissionError(
                    "cancellation_outcome_unknown_requires_reconciliation"
                )
            snapshot = self.broker.account_snapshot()
            self.check_account_risk(snapshot)
            halted = self.kill_switch.status().state == "halted"
            if halted and not (allow_halted_reduction and request.reduce_only):
                raise PermissionError("kill_switch_halted")
            now = self.clock.now()
            if not self.armed and not (
                self.shutdown_only
                and allow_halted_reduction
                and request.reduce_only
                and request.order_type == "stop"
            ):
                raise PermissionError("deployment_not_armed")
            self.authorize(request, now)
            daily_buy_notional = None
            if self.limits.max_daily_buy_equity_fraction is not None:
                local = now.astimezone(self.timezone)
                start = local.replace(hour=0, minute=0, second=0, microsecond=0)
                entries = self.broker.fetch_statement_entries(
                    start, now + timedelta(microseconds=1)
                )
                daily_buy_notional = Decimal(0)
                for entry in entries:
                    if (
                        entry.kind == "fill"
                        and entry.symbol not in self.limits.allocation_excluded_symbols
                    ):
                        if (
                            entry.quantity is None
                            or entry.price is None
                            or entry.currency != snapshot.currency
                        ):
                            raise ValueError("unverified_daily_execution_notional")
                        if entry.quantity > 0:
                            spec = self.broker.symbol_spec(entry.symbol)
                            if spec.currency != snapshot.currency:
                                raise ValueError("unverified_daily_execution_notional")
                            daily_buy_notional += (
                                entry.quantity * entry.price * spec.contract_size
                            )
            risk_receipt = check_broker_order(
                request,
                broker=self.broker,
                snapshot=snapshot,
                limits=self.limits,
                now=now,
                clock=self.clock,
                daily_buy_notional=daily_buy_notional,
            )
            self.authorize(request, self.clock.now())
            if self.kill_switch.status().state == "halted" and not (
                allow_halted_reduction and request.reduce_only
            ):
                raise PermissionError("kill_switch_halted")
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute(
                    "INSERT INTO broker_risk_receipts VALUES (?,?)",
                    (request.client_order_id, json.dumps(risk_receipt)),
                )
                db.execute(
                    "INSERT INTO broker_submissions VALUES (?,?,NULL)",
                    (request.client_order_id, request_json),
                )
            try:

                def ready():
                    """只在实际发出前复核授权和条件，未知写入仍保留原身份。"""
                    instant = self.clock.now()
                    self.authorize(request, instant)
                    if self.kill_switch.status().state == "halted" and not (
                        allow_halted_reduction and request.reduce_only
                    ):
                        raise PermissionError("kill_switch_halted")
                    return not request.condition or request.condition.satisfied(
                        self.broker, self.clock.now()
                    )

                guarded = getattr(self.broker, "submit_checked", None)
                if request.condition and callable(guarded):
                    result = guarded(request, ready)
                elif request.condition and not ready():
                    result = BrokerOrderStatus(
                        order_id="retired:" + request.client_order_id,
                        request=request,
                        state="canceled",
                        broker_status="condition_unavailable",
                    )
                else:
                    result = self.broker.submit_order(request)
            except Exception:
                self.armed = False
                self.kill_switch.halt(
                    "submission_outcome_unknown_requires_reconciliation"
                )
                raise
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE broker_submissions SET result=? WHERE client_id=?",
                    (result.model_dump_json(), request.client_order_id),
                )
                row = db.execute(
                    "SELECT body FROM broker_risk_baseline WHERE id=1"
                ).fetchone()
                baseline = json.loads(row[0])
                baseline["rejects"] = (
                    baseline["rejects"] + 1 if result.state == "rejected" else 0
                )
                db.execute(
                    "UPDATE broker_risk_baseline SET body=? WHERE id=1",
                    (json.dumps(baseline),),
                )
            if baseline["rejects"] >= self.limits.max_consecutive_rejects:
                self.kill_switch.halt(
                    "consecutive_broker_rejects", "consecutive_rejects"
                )
            return result

    def recorded_submission(self, client_id):
        """读取账户已保存的原提交，未知结果保持禁止重发。"""
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute(
                "SELECT result FROM broker_submissions WHERE client_id=?", (client_id,)
            ).fetchone()
        if row and row[0] is None:
            raise PermissionError("submission_outcome_unknown_requires_reconciliation")
        return BrokerOrderStatus.model_validate_json(row[0]) if row else None

    def submission_phase(self, client_id):
        """发送前先提交意图；异常后据持久阶段区分未发出与结果未知。"""
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute(
                "SELECT result FROM broker_submissions WHERE client_id=?", (client_id,)
            ).fetchone()
        return (
            "not_submitted"
            if row is None
            else "unknown"
            if row[0] is None
            else "recorded"
        )

    def require_known_outcomes(self):
        """正式停止只有在账户提交和撤单都已结清时才能签收。"""
        with closing(sqlite3.connect(self.database)) as db:
            if db.execute(
                "SELECT 1 FROM broker_cancellations WHERE result IS NULL LIMIT 1"
            ).fetchone():
                raise PermissionError(
                    "cancellation_outcome_unknown_requires_reconciliation"
                )
            if db.execute(
                "SELECT 1 FROM broker_submissions WHERE result IS NULL LIMIT 1"
            ).fetchone():
                raise PermissionError(
                    "submission_outcome_unknown_requires_reconciliation"
                )

    def reconcile_submission(self, client_id):
        """只采信券商对原请求的正向回执，查询为空时保持原账本和账户锁。"""
        lookup = getattr(self.broker, "lookup_submission", None)
        if not callable(lookup):
            raise ValueError("券商缺少订单身份核对能力")
        with (
            exclusive_lock(self.database.with_suffix(".submission.lock"), wait=False),
            closing(sqlite3.connect(self.database)) as db,
            db,
        ):
            previous = db.execute(
                "SELECT request,result FROM broker_submissions WHERE client_id=?",
                (client_id,),
            ).fetchone()
            if previous is None:
                raise ValueError("账户账本没有该订单身份")
            if previous[1] is not None:
                return BrokerOrderStatus.model_validate_json(previous[1])
            receipt = db.execute(
                "SELECT body FROM broker_risk_receipts WHERE client_id=?", (client_id,)
            ).fetchone()
            if not receipt:
                raise ValueError("原请求缺少可核验的发送起点")
            request = BrokerOrderRequest.model_validate_json(previous[0])
            start = datetime.fromisoformat(json.loads(receipt[0])["at"])
            end = self.clock.now()

            def record(state, gap=None):
                """只记录核对证据，失败也保留原单未知和原账户停单。"""
                body = dict(
                    start=start.isoformat(), end_exclusive=end.isoformat(), state=state
                )
                if gap is not None:
                    body["clock"] = [d.isoformat() for d in gap.verified]
                    body["gap"] = [d.isoformat() for d in gap.gap]
                db.execute(
                    "CREATE TABLE IF NOT EXISTS broker_submission_checks "
                    "(client_id TEXT NOT NULL,body TEXT NOT NULL)"
                )
                db.execute(
                    "INSERT INTO broker_submission_checks VALUES (?,?)",
                    (client_id, json.dumps(body)),
                )
                if state != "matched":
                    db.commit()

            try:
                result = lookup(request, start, end)
                if result is not None:
                    result = BrokerOrderStatus.model_validate(result)
                    if result.request != request or not result.order_id:
                        raise ValueError("订单回执与原请求不符")
            except HistoryClockGap as exc:
                record("clock_gap", exc)
                raise
            except Exception:
                record("failed")
                raise
            if result is None:
                record("unmatched")
                raise ValueError("券商没有返回可唯一关联的原订单回执，结果仍未知")
            record("matched")
            db.execute(
                "UPDATE broker_submissions SET result=? "
                "WHERE client_id=? AND result IS NULL",
                (result.model_dump_json(), client_id),
            )
            row = db.execute(
                "SELECT body FROM broker_risk_baseline WHERE id=1"
            ).fetchone()
            baseline = json.loads(row[0])
            baseline["rejects"] = (
                baseline["rejects"] + 1 if result.state == "rejected" else 0
            )
            db.execute(
                "UPDATE broker_risk_baseline SET body=? WHERE id=1",
                (json.dumps(baseline),),
            )
            return result

    def order_status(self, ticket, request):
        """核对查询票号与原客户条款，拒绝将别的订单回报用于释放资金。"""
        result = BrokerOrderStatus.model_validate(
            self.broker.order_status(ticket, request)
        )
        if result.order_id != ticket or result.request != request:
            raise ValueError("原票查询返回了其他订单的条款")
        return result

    def reconcile_cancellation(self, order_id):
        """按原票权威终态结清未知撤单，保持账户停单和人工授权独立。"""
        lookup = getattr(self.broker, "order_status", None)
        if not callable(lookup):
            raise ValueError("券商缺少原票状态核对能力")
        with exclusive_lock(self.database.with_suffix(".submission.lock"), wait=False):
            with closing(sqlite3.connect(self.database)) as db:
                cancellation = db.execute(
                    "SELECT result FROM broker_cancellations WHERE order_id=?",
                    (order_id,),
                ).fetchone()
                rows = db.execute(
                    "SELECT request,result FROM broker_submissions "
                    "WHERE result IS NOT NULL ORDER BY rowid DESC"
                ).fetchall()
            if cancellation is None:
                raise ValueError("账户账本没有该撤单身份")
            if cancellation[0]:
                saved = json.loads(cancellation[0])
                if "request" in saved:
                    return BrokerOrderStatus.model_validate(saved)
            original = next(
                (
                    request
                    for request, result in rows
                    if json.loads(result)["order_id"] == order_id
                ),
                None,
            )
            if original is None:
                raise ValueError("撤单缺少原始下单回执")
            request = BrokerOrderRequest.model_validate_json(original)
            result = BrokerOrderStatus.model_validate(lookup(order_id, request))
            if (
                result.order_id != order_id
                or result.request != request
                or result.state not in {"filled", "canceled"}
                or result.filled_quantity > request.quantity
                or result.state == "filled"
                and result.filled_quantity != request.quantity
            ):
                raise ValueError("原撤单缺少可唯一关联的权威终态，结果仍未知")
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute(
                    "UPDATE broker_cancellations SET result=? "
                    "WHERE order_id=? AND result IS NULL",
                    (result.model_dump_json(), order_id),
                )
            return result

    def cancel_order(self, order_id, *, request=None):
        """停单状态仍允许撤单，券商负责最终归属核验。"""
        with exclusive_lock(self.database.with_suffix(".submission.lock"), wait=False):
            with closing(sqlite3.connect(self.database)) as db:
                previous = db.execute(
                    "SELECT result FROM broker_cancellations WHERE order_id=?",
                    (order_id,),
                ).fetchone()
            if previous:
                if previous[0] is None:
                    raise PermissionError(
                        "cancellation_outcome_unknown_requires_reconciliation"
                    )
                return json.loads(previous[0])
            if order_id not in {r.order_id for r in self.broker.open_orders()}:
                if request is not None:
                    status = self.order_status(order_id, request)
                    if status.state in {"filled", "canceled", "rejected"}:
                        return status.model_dump(mode="json")
                raise ValueError("order_not_owned")
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute(
                    "INSERT INTO broker_cancellations VALUES (?,?,NULL)",
                    (order_id, self.clock.now().isoformat()),
                )
            try:
                self.broker.cancel_order(order_id)
                if hasattr(self.broker, "wait_for_order"):
                    result = self.broker.wait_for_order(
                        order_id, statuses={"Cancelled", "ApiCancelled", "Filled"}
                    )
                else:
                    result = {"cancel_requested": True}
            except Exception:
                self.armed = False
                self.kill_switch.halt(
                    "cancellation_outcome_unknown_requires_reconciliation"
                )
                raise
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute(
                    "UPDATE broker_cancellations SET result=? WHERE order_id=?",
                    (json.dumps(result), order_id),
                )
            return result
