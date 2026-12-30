"""由明确的账户、时钟和授权函数驱动订单校验、幂等提交及账户风险控制。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal

from qrs.brokers.accounts import evidence
from qrs.brokers.accounts.funding import PaymentDenied
from qrs.brokers.contracts import (
    BrokerOrderRequest,
    BrokerOrderStatus,
    HistoryClockGap,
    QuoteUnavailable,
    WriteNotAttempted,
)
from qrs.brokers.orders.identity import OrderBook
from qrs.brokers.risk.limits import check_broker_order
from qrs.brokers.risk.stop import _boundary
from qrs.storage.locking import exclusive_lock


def _payment_facts(snapshot, positions, orders):
    """比较付款所依赖的身份、资金、仓位和余单，忽略纯查询时刻的变化。"""
    return (
        snapshot.account_id,
        snapshot.currency,
        dict(snapshot.cash_by_currency)
        if snapshot.cash_by_currency is not None
        else None,
        dict(snapshot.settled_by_currency)
        if snapshot.settled_by_currency is not None
        else None,
        snapshot.available_funds,
        sorted((p.symbol, p.position_id, p.quantity) for p in positions),
        sorted(
            (o.order_id, o.request.model_dump_json(), o.filled_quantity, o.state)
            for o in orders
        ),
    )


class AccountOrderSession:
    """每笔订单在账户锁内读取最新事实，未知提交保留原身份等待核对。"""

    def __init__(self, broker, *, clock, limits, kill_switch, timezone, authorize):
        """绑定账户依赖，授权函数在每次实际发送前执行。"""
        self.armed = False
        self.shutdown_only = False
        self._confirmed_exit = None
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
        if callable(getattr(type(self.broker), "risk_day", None)):
            day = self.broker.risk_day(snapshot.observed_at, self.timezone).isoformat()
        elif getattr(self.broker, "arca_account", False):
            from qrs.data.instruments.calendar import arca_trade_date

            day = arca_trade_date(snapshot.observed_at).isoformat()
        else:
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
            if not row or json.loads(row[0]) != baseline:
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

    def _record_check(self, client_id, request, receipt, blocked=None):
        """风控依据和发送阶段同时提交，拒绝的原请求在同一事务内结束。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT INTO broker_risk_receipts VALUES (?,?)",
                (client_id, json.dumps(receipt)),
            )
            db.execute(
                "INSERT INTO broker_submissions VALUES (?,?,?)",
                (client_id, request, blocked.model_dump_json() if blocked else None),
            )

    def submit_order(
        self,
        request: BrokerOrderRequest,
        *,
        allow_halted_reduction=False,
        withdrawn=None,
        released_by=None,
    ):
        """发送前再次读取账户、行情及锁；所有超限整单拒绝。"""
        revision = (self.kill_switch.epoch, self.kill_switch.sequence())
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
            paired = (
                bool(released_by)
                and self.broker.adapter_id == "ibkr"
                and getattr(getattr(self.broker, "config", None), "environment", None)
                == "paper"
                and getattr(
                    getattr(getattr(self, "manifest", None), "execution_policy", None),
                    "protection_recheck_seconds",
                    0,
                )
                and request.side == "sell"
                and request.reduce_only
                and not request.condition
                and not request.arca_session
            )
            restoring = False
            if request.replaces_order_id:
                with closing(sqlite3.connect(self.database)) as db:
                    book = OrderBook(db)
                    root = book.for_change(request)
                    prior = book.current[root]
                    if self.broker.adapter_id == "ibkr" and any(
                        book.roots[client] == root
                        and all(
                            getattr(v.request, k) == getattr(request, k)
                            for k in ("quantity", "limit_price", "stop_price")
                        )
                        for client, v in book.actions.items()
                    ):
                        if not (
                            paired
                            and released_by == prior.request.client_order_id
                            and request.preserves_protection(prior.request)
                            and request.quantity > prior.request.quantity
                        ):
                            raise PermissionError(
                                "IBKR 旧条款回报无法区分，不得重用已发版本"
                            )
                        restoring = True
            previous_terms = prior.request if request.replaces_order_id else None
            strengthens = request.preserves_protection(previous_terms)
            self._protecting_request = request if strengthens else None
            manual = False
            if allow_halted_reduction and request.reduce_only and withdrawn is not None:
                with closing(sqlite3.connect(self.database)) as db:
                    manual = (
                        db.execute(
                            "SELECT 1 FROM broker_manual_actions "
                            "WHERE client_id=? AND request=?",
                            (request.client_order_id, request_json),
                        ).fetchone()
                        is not None
                    )
            halted_permission = allow_halted_reduction and (
                strengthens or manual or request is self._confirmed_exit
            )
            capture = getattr(type(self.broker), "protection_snapshot", None)
            protection = None
            if callable(capture) and request.persistent_protection:
                protection = capture(self.broker, request)
                (snapshot, positions, orders), verify_account, original = protection
            else:
                guard = getattr(self.broker, "submission_guard", None)
                verify_account = guard() if callable(guard) else None
                snapshot = self.broker.account_snapshot()
            if restoring:
                active = (
                    [o for o in orders if o.request.symbol == request.symbol]
                    if protection
                    else []
                )
                if (
                    len(active) != 1
                    or active[0].order_id != request.replaces_order_id
                    or not original
                    or sum(p.quantity for p in positions if p.symbol == request.symbol)
                    != request.quantity - active[0].filled_quantity
                ):
                    raise PermissionError(
                        "同票恢复缺少唯一原票、实际余仓或无竞争委托证据"
                    )
            if (
                request.replaces_order_id
                and self._working_order(
                    prior.order_id,
                    root,
                    prior.request,
                    orders=orders if protection else None,
                )
                is None
            ):
                raise ValueError("改单缺少活动原票")
            self.check_account_risk(snapshot)
            halted = self.kill_switch.status().state == "halted"
            if halted and not (halted_permission):
                raise PermissionError("kill_switch_halted")
            now = self.clock.now()
            if not self.armed and not (
                self.shutdown_only
                and halted_permission
                and request.reduce_only
                and (
                    request.order_type == "stop"
                    or (halted and request is self._confirmed_exit)
                )
            ):
                raise PermissionError("deployment_not_armed")
            self.authorize(request, now)
            budget_proof = None
            daily_buy_notional = None
            if (
                self.limits.max_daily_buy_equity_fraction is not None
                and request.side == "buy"
                and request.symbol not in self.limits.allocation_excluded_symbols
            ):
                local = now.astimezone(self.timezone)
                start = local.replace(hour=0, minute=0, second=0, microsecond=0)
                if callable(getattr(type(self.broker), "daily_execution_start", None)):
                    start = self.broker.daily_execution_start(now, self.timezone)
                elif getattr(self.broker, "arca_account", False):
                    from qrs.data.instruments.calendar import (
                        arca_bounds,
                        arca_trade_date,
                    )

                    start = arca_bounds(arca_trade_date(now), "overnight")[0]
                entries, budget_proof = evidence.budget_read(
                    self.broker, self.database, start, now + timedelta(microseconds=1)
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
            payment_inventory = (positions, orders) if protection else None
            verify_payment = None
            payment_facts = None
            if (
                self.limits.checks_payment
                and request.side == "buy"
                and not request.reduce_only
            ):
                read_batch = getattr(self.broker, "portfolio_snapshot", None)
                if callable(read_batch):
                    fresh, positions, orders = read_batch()
                    verify_payment = self.broker.require_portfolio_current
                    payment_inventory = (positions, orders)
                else:
                    fresh = self.broker.account_snapshot()
                    payment_inventory = (
                        self.broker.positions(),
                        self.broker.open_orders(),
                    )
                    payment_facts = _payment_facts(fresh, *payment_inventory)
                if snapshot.account_id != fresh.account_id:
                    raise ValueError("payment_account_changed")
                if snapshot.currency != fresh.currency:
                    raise ValueError("payment_currency_changed")
                snapshot = fresh
                self.check_account_risk(snapshot)
                now = self.clock.now()
            try:
                risk_receipt = getattr(self, "check_order", check_broker_order)(
                    request,
                    broker=self.broker,
                    snapshot=snapshot,
                    limits=self.limits,
                    now=now,
                    clock=self.clock,
                    daily_buy_notional=daily_buy_notional,
                    payment_inventory=payment_inventory,
                )
            except PaymentDenied as error:
                # 账户未交给券商的支付拒绝也有终态。迟到账不能使原身份再次参与发送。
                blocked = BrokerOrderStatus(
                    order_id="retired:" + request.client_order_id,
                    request=request,
                    state="canceled",
                    broker_status="not_submitted",
                )
                denial = dict(
                    accepted=False,
                    reason=str(error),
                    payment=error.plan,
                    at=self.clock.now().isoformat(),
                )
                self._record_check(
                    request.client_order_id, request_json, denial, blocked
                )
                raise
            except (QuoteUnavailable, ValueError) as error:
                # 报价触发条件在发送前失效。保留同一客户号和未发终态，禁止重发。
                night_limit = (
                    self.broker.adapter_id == "alpaca"
                    and getattr(self.broker, "environment", None) == "paper"
                    and getattr(self.broker, "overnight", None) is not None
                    and request.order_type == "limit"
                    and not request.replaces_order_id
                )
                conditional_buy = (
                    request.condition
                    and not request.reduce_only
                    and not request.replaces_order_id
                    and request.side == "buy"
                    and self.broker.adapter_id == "ibkr"
                    and getattr(
                        getattr(self.broker, "config", None), "environment", None
                    )
                    == "paper"
                )
                paired_exit = (
                    paired
                    and request.order_type == "market"
                    and not request.replaces_order_id
                    and (
                        isinstance(error, QuoteUnavailable)
                        and error.symbol == request.symbol
                        or type(error) is ValueError
                        and str(error) == "stale_quote"
                    )
                )
                if not (night_limit or conditional_buy or paired_exit) or not (
                    isinstance(error, QuoteUnavailable) or str(error) == "stale_quote"
                ):
                    raise
                blocked = BrokerOrderStatus(
                    order_id="retired:" + request.client_order_id,
                    request=request,
                    state="canceled",
                    broker_status="not_submitted"
                    if night_limit or paired_exit
                    else "condition_unavailable",
                    reason="quote_unavailable_before_send"
                    if night_limit or paired_exit
                    else None,
                )
                self._record_check(
                    request.client_order_id,
                    request_json,
                    dict(
                        accepted=False,
                        reason=str(error),
                        at=self.clock.now().isoformat(),
                        **({"released_by": released_by} if paired_exit else {}),
                    ),
                    blocked,
                )
                return blocked
            if paired:
                risk_receipt["released_by"] = released_by
                risk_receipt["requires_fresh_readback"] = restoring
            renewal = request.client_order_id in getattr(
                self, "protection_renewals", ()
            )
            recheck = request.client_order_id in getattr(
                self, "protection_rechecks", ()
            )
            if recheck:
                if not protection or not strengthens or request.side != "sell":
                    raise PermissionError("复核动作未补强原保护")
                risk_receipt["rechecked_unwritten_stop"] = True
            if renewal:
                if (
                    not protection
                    or not request.preserves_protection()
                    or request.side != "sell"
                    or sum(p.quantity for p in positions if p.symbol == request.symbol)
                    != request.quantity
                    or any(ticket.request.symbol == request.symbol for ticket in orders)
                ):
                    raise PermissionError("过期重核时余仓不符或仍有竞争委托")
                risk_receipt["renewed_unsent_stop"] = True
            if protection:
                risk_receipt["protection_snapshot"] = dict(
                    at=snapshot.observed_at.isoformat(),
                    account=snapshot.account_id,
                    original=original,
                    stage="prepared",
                )
            if budget_proof:
                risk_receipt["execution_evidence"] = {
                    "start": budget_proof[0].isoformat(),
                    "end": budget_proof[1].isoformat(),
                    "version": budget_proof[2],
                }
            if verify_payment:
                verify_payment()
            self.authorize(request, self.clock.now())
            if self.kill_switch.status().state == "halted" and not (halted_permission):
                raise PermissionError("kill_switch_halted")
            self._record_check(request.client_order_id, request_json, risk_receipt)
            gate_failed = False
            gate_passed = False

            def cross():
                """在原生写入前最后确认，后到停止只处理在途责任。"""
                nonlocal gate_failed, gate_passed
                try:

                    def permit():
                        """按原账户水位及控制版本确认最后可撤回点，包括已授权的减仓。"""
                        now = self.clock.now()
                        self.authorize(request, now)
                        if request.submit_before and now >= request.submit_before:
                            raise PermissionError("order_expired_at_boundary")
                        self.kill_switch.permit(
                            revision,
                            reduction=halted_permission,
                        )
                        if (
                            payment_inventory is not None
                            and not 0
                            <= (now - snapshot.observed_at).total_seconds()
                            <= self.limits.max_quote_age_seconds
                        ):
                            raise evidence.EvidenceChanged("currency_evidence_expired")
                        if protection:
                            if "protective_valuation" in risk_receipt:
                                start, end = self.limits.paper_stop_mark_window
                                if not start <= now < end:
                                    raise evidence.EvidenceChanged(
                                        "protection_valuation_expired"
                                    )
                            basis = datetime.fromisoformat(
                                risk_receipt["price_observed_at"]
                            )
                            if (
                                not 0
                                <= (now - basis).total_seconds()
                                <= self.limits.max_quote_age_seconds
                            ):
                                raise evidence.EvidenceChanged(
                                    "protection_price_expired"
                                )
                        if renewal or recheck:
                            price = self.broker.latest_quote(request.symbol)
                            instant = self.clock.now()
                            if (
                                price.symbol != request.symbol
                                or price.bid <= request.stop_price
                                or not 0
                                <= (instant - price.observed_at).total_seconds()
                                <= self.limits.max_quote_age_seconds
                                or instant >= request.submit_before
                            ):
                                raise PermissionError(
                                    "保护重核时价格已穿越止损、过期或标的不符"
                                )
                            self.authorize(request, instant)
                            self.kill_switch.permit(
                                revision, reduction=halted_permission
                            )
                        if verify_account:
                            verify_account()
                        guard = getattr(self, "intervention_guard", None)
                        if guard is not None:
                            guard(request)
                        if withdrawn is not None and withdrawn():
                            raise evidence.EvidenceChanged("人工指令已中止")

                    evidence.cross_check(
                        self.database,
                        budget_proof,
                        permit,
                    )
                except Exception:
                    gate_failed = True
                    raise
                gate_passed = True

            try:

                def ready():
                    """最终核实同一时点交易价格、触发条件、权限和账户，检查函数无发送能力。"""
                    nonlocal gate_failed, gate_passed
                    try:
                        if request.condition or request.arca_session:
                            try:
                                quote = self.broker.latest_quote(request.symbol)
                                dependency = (
                                    self.broker.latest_quote(request.condition.symbol)
                                    if request.condition
                                    and request.condition.symbol != request.symbol
                                    else quote
                                )
                            except QuoteUnavailable:
                                return False
                        if verify_payment:
                            verify_payment()
                        elif payment_facts is not None:
                            latest = self.broker.account_snapshot()
                            if _payment_facts(
                                latest,
                                self.broker.positions(),
                                self.broker.open_orders(),
                            ) != payment_facts or not (
                                snapshot.observed_at
                                <= latest.observed_at
                                <= self.clock.now()
                            ):
                                raise evidence.EvidenceChanged("payment_facts_changed")
                        halted = self.kill_switch.status().state == "halted"
                        instant = self.clock.now()
                        self.authorize(request, instant)
                        if halted and not (halted_permission):
                            raise PermissionError("kill_switch_halted")
                        instant = self.clock.now()
                        if request.submit_before and instant >= request.submit_before:
                            return False
                        if request.condition or request.arca_session:
                            if (
                                quote.symbol != request.symbol
                                or not 0
                                <= (instant - quote.observed_at).total_seconds()
                                <= self.limits.max_quote_age_seconds
                            ):
                                return False
                            if not request.reduce_only and quote.ask > Decimal(
                                risk_receipt["risk_price"]
                            ):
                                return False
                            if (
                                request.arca_session
                                and not request.arca_session.executable(quote, instant)
                            ):
                                return False
                            if request.condition and not request.condition.accepts(
                                dependency, instant
                            ):
                                return False
                        if verify_account:
                            verify_account()
                        if self.broker.adapter_id != "ibkr":
                            cross()
                        return True
                    except Exception:
                        gate_failed = True
                        raise

                guarded = getattr(self.broker, "submit_checked", None)
                if callable(guarded):
                    token = _boundary.set(cross)
                    try:
                        result = (
                            guarded(request, ready, protection=protection)
                            if protection
                            else guarded(request, ready)
                        )
                    finally:
                        _boundary.reset(token)
                elif not ready():
                    result = BrokerOrderStatus(
                        order_id="retired:" + request.client_order_id,
                        request=request,
                        state="canceled",
                        broker_status="condition_unavailable",
                    )
                else:
                    result = self.broker.submit_order(request)
                if restoring and gate_passed:
                    # 同样的数量和价格曾在本票出现。重新查询全部原票和逐笔，
                    # 禁止将缓存的历史受理或先前版本的状态用作本次确认。
                    result = self.broker.lookup_submission(
                        request, now, self.clock.now(), original=original
                    )
                    if (
                        not result
                        or result.request != request
                        or result.order_id != prior.order_id
                        or result.state not in {"open", "partially_filled", "filled"}
                        or result.filled_quantity < active[0].filled_quantity
                    ):
                        raise PermissionError("同票恢复写出后未获得完整新回读")
            except Exception as exc:
                # 仅对提交前已拦截的请求保留账户减仓入口。
                stopped_before_send = (
                    gate_failed
                    and not gate_passed
                    and self.kill_switch.blocked
                    and getattr(self, "writer_held", False)
                )
                invalidated = (
                    gate_failed
                    and not gate_passed
                    and isinstance(exc, evidence.EvidenceChanged)
                )
                if not stopped_before_send and not invalidated:
                    self.armed = False
                if (gate_failed and not gate_passed) or isinstance(
                    exc, WriteNotAttempted
                ):
                    blocked = BrokerOrderStatus(
                        order_id="retired:" + request.client_order_id,
                        request=request,
                        state="canceled",
                        broker_status="not_submitted",
                        reason=str(exc),
                    )
                    with closing(sqlite3.connect(self.database)) as db, db:
                        db.execute(
                            "UPDATE broker_submissions SET result=? "
                            "WHERE client_id=? AND result IS NULL",
                            (blocked.model_dump_json(), request.client_order_id),
                        )
                    if (
                        not stopped_before_send
                        and not invalidated
                        and self.kill_switch.status().state != "halted"
                    ):
                        self.kill_switch.halt("submission_preflight_failed")
                else:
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
                if baseline != json.loads(row[0]):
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
        if (
            row
            and row[0]
            and json.loads(row[0]).get("broker_status") == "not_submitted"
        ):
            return "retired_before_send"
        return (
            "not_submitted"
            if row is None
            else "unknown"
            if row[0] is None
            else "recorded"
        )

    def unknown_submissions(self):
        """未知写出必须按可能成交的原数量计入在途，禁止用委托列表缺席解除责任。"""
        with closing(sqlite3.connect(self.database)) as db:
            return [
                BrokerOrderRequest.model_validate_json(row[0])
                for row in db.execute(
                    "SELECT request FROM broker_submissions WHERE result IS NULL"
                )
            ]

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
                if request.replaces_order_id and self.broker.adapter_id == "ibkr":
                    proof = json.loads(receipt[0]).get("protection_snapshot", {})
                    if proof.get("account") != self.broker.config.account_digest:
                        raise ValueError("缺少同一账户的原票修改前证据")
                    result = lookup(request, start, end, original=proof.get("original"))
                else:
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

    def _working_order(self, ticket, root, request, *, orders=None):
        """修改和撤单必须针对当前仍可控制且条款匹配的原票。"""
        matches = [
            v
            for v in (orders if orders is not None else self.broker.open_orders())
            if v.order_id == ticket
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("开放票号不唯一")
        active = matches[0].request
        if active.client_order_id not in {root, request.client_order_id} or any(
            getattr(active, key) != getattr(request, key)
            for key in (
                "symbol",
                "side",
                "quantity",
                "order_type",
                "limit_price",
                "stop_price",
                "time_in_force",
            )
        ):
            raise ValueError("开放委托不属于指定原票或条款不符")
        return matches[0]

    def reconcile_cancellation(self, order_id, *, client_id=None):
        """只查指定原单，短票冲突时要求给出客户引用。"""
        with exclusive_lock(self.database.with_suffix(".submission.lock"), wait=False):
            with closing(sqlite3.connect(self.database)) as db:
                book = OrderBook(db)
                root = book.resolve(order_id, client=client_id)
                request = book.current[root].request
                key, raw = book.cancellation(db, root)
                if not db.execute(
                    "SELECT 1 FROM broker_cancellations WHERE order_id=?", (key,)
                ).fetchone():
                    raise ValueError("账户账本没有该撤单身份")
            if raw and "request" in json.loads(raw):
                result = BrokerOrderStatus.model_validate_json(raw)
            else:
                result = self.order_status(order_id, request)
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
                    "UPDATE broker_cancellations SET result=? WHERE order_id=? AND "
                    "result IS NULL",
                    (result.model_dump_json(), key),
                )
            return result

    def cancel_order(self, order_id, *, request=None):
        """一个原单只登记一次撤单动作。请求超时保留占用并按客户引用核对。"""
        with exclusive_lock(self.database.with_suffix(".submission.lock"), wait=False):
            with closing(sqlite3.connect(self.database)) as db:
                book = OrderBook(db)
                root = book.resolve(order_id, request)
                request = book.current[root].request
                key, previous = book.cancellation(db, root)
                exists = db.execute(
                    "SELECT 1 FROM broker_cancellations WHERE order_id=?", (key,)
                ).fetchone()
            if exists:
                if previous is None:
                    raise PermissionError(
                        "cancellation_outcome_unknown_requires_reconciliation"
                    )
                saved = json.loads(previous)
                if "request" in saved:
                    status = BrokerOrderStatus.model_validate(saved)
                    if status.order_id != order_id or status.request != request:
                        raise ValueError("缓存撤单身份或条款冲突")
                else:
                    status = self.order_status(order_id, request)
                if status.state not in {"filled", "canceled", "rejected"}:
                    raise ValueError("撤单终态仍未知")
                return status.model_dump(mode="json")
            if self._working_order(order_id, root, request) is None:
                status = self.order_status(order_id, request)
                if status.state in {"filled", "canceled", "rejected"}:
                    return status.model_dump(mode="json")
                raise ValueError("order_not_owned")
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute(
                    "INSERT INTO broker_cancellations VALUES (?,?,NULL)",
                    (key, self.clock.now().isoformat()),
                )
            try:
                checked = getattr(self.broker, "cancel_checked", None)
                if callable(checked):
                    checked(order_id, root, request)
                else:
                    self.broker.cancel_order(order_id)
                if hasattr(self.broker, "wait_for_order"):
                    result = self.broker.wait_for_order(
                        order_id, statuses={"Cancelled", "ApiCancelled", "Filled"}
                    )
                    if result.get("intent_id") != root:
                        raise ValueError("撤单回报不属于原票")
                else:
                    status = self.order_status(order_id, request)
                    if status.state not in {"filled", "canceled", "rejected"}:
                        raise ValueError("撤单已请求，终态仍未知")
                    result = status.model_dump(mode="json")
            except WriteNotAttempted as exc:
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute(
                        "UPDATE broker_cancellations SET result=? WHERE order_id=? AND "
                        "result IS NULL",
                        (json.dumps(dict(phase="not_submitted", reason=str(exc))), key),
                    )
                self.armed = False
                self.kill_switch.halt("cancellation_preflight_failed")
                raise
            except Exception:
                self.armed = False
                self.kill_switch.halt(
                    "cancellation_outcome_unknown_requires_reconciliation"
                )
                raise
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute(
                    "UPDATE broker_cancellations SET result=? WHERE order_id=? AND "
                    "result IS NULL",
                    (json.dumps(result), key),
                )
            return result
