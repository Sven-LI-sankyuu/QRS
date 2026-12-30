"""人工指令只固定一次目标，复用账户订单会话，不伪造策略日志或成交。"""

import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from decimal import ROUND_DOWN, Decimal
from time import monotonic_ns
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.brokers.accounts.evidence import EvidenceChanged
from qrs.brokers.accounts.funding import PaymentDenied
from qrs.brokers.contracts import BrokerOrderRequest

from .identity import OrderBook


class Command(BaseModel):
    """本机可信入口赋予操作者身份，命令只能决定本次条款。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    action: Literal[
        "buy",
        "sell",
        "cancel",
        "replace",
        "trim",
        "flatten",
        "abort",
        "pause",
        "continue",
        "halt",
        "enable",
    ]
    deadline: AwareDatetime
    symbol: str | None = None
    quantity: Decimal | None = Field(default=None, gt=0)
    position_id: str | None = Field(
        default=None, min_length=1, exclude_if=lambda v: v is None
    )
    price: Decimal | None = Field(default=None, gt=0)
    prices: dict[str, Decimal] = Field(default_factory=dict)
    fraction: Decimal | None = Field(default=None, gt=0, lt=1)
    floor: Decimal | None = Field(default=None, ge=0, le=1)
    target: str | None = None
    sequence: int | None = None
    resume: bool = False
    reason: str | None = Field(default=None, max_length=256, min_length=1)


class ManualControl:
    """账户命令按身份去重。停单独立于慢操作，撤单、部分成交和复核共用原单。"""

    def __init__(self, account):
        """每个写入者只装配一次。"""
        self.account = account
        self.mutex = threading.RLock()
        self.aborted = set()
        self.control_lock = threading.RLock()
        self.paused = False
        self.pending_stop = {}
        self.pending_orders = {}
        self.review_error = None
        self.review_stop_pending = False
        self.revision = 0
        with closing(sqlite3.connect(account.database)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_commands(id TEXT PRIMARY "
                "KEY,operator TEXT NOT NULL,terms TEXT NOT NULL,receipt TEXT NOT "
                "NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_manual_actions(client_id TEXT "
                "PRIMARY KEY,command_id TEXT NOT NULL,at TEXT NOT NULL,request TEXT "
                "NOT NULL)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS account_intervention(id INTEGER PRIMARY "
                "KEY, revision INTEGER NOT NULL, paused INTEGER NOT NULL)"
            )
            row = db.execute(
                "SELECT revision,paused FROM account_intervention WHERE id=1"
            ).fetchone()
            if row:
                self.revision, self.paused = row[0], bool(row[1])
            self.known = {
                row[0] for row in db.execute("SELECT id FROM broker_commands")
            }

    def _change(self, paused, expected=None):
        """即时撤销旧自动意图，受理序号与停止状态跨进程保留。"""
        with self.control_lock:
            if expected is not None and expected != self.revision:
                raise PermissionError("自动意图恢复依据已失效")
            self.revision += 1
            token = self.revision
            if paused:
                self.paused = True
        with closing(sqlite3.connect(self.account.database)) as db, db:
            db.execute(
                "INSERT INTO account_intervention VALUES(1,?,?) ON CONFLICT(id) DO "
                "UPDATE SET revision=excluded.revision,paused=excluded.paused WHERE "
                "revision<excluded.revision",
                (token, paused),
            )
        with self.control_lock:
            if token != self.revision:
                raise PermissionError("期间已有更新的干预")
            self.paused = paused
        return token

    def _cancel_ordinary(self, *, scope=None, only_strategy=False):
        """只撤同账本可控的普通委托，保留未知来源、保护与减仓。"""
        outstanding = []
        with closing(sqlite3.connect(self.account.database)) as db:
            book = OrderBook(db)
            manual = {
                v[0] for v in db.execute("SELECT client_id FROM broker_manual_actions")
            }
        for active in self.account.broker.open_orders():
            req = active.request
            if scope is not None and req.symbol not in scope:
                continue
            root = book.roots.get(req.client_order_id)
            if not root:
                outstanding.append(req.symbol)
                continue
            known = book.current[root]
            if (
                known.request.reduce_only
                or known.request.order_type == "stop"
                or (only_strategy and root in manual)
            ):
                continue
            if known.order_id != active.order_id:
                raise ValueError("活动单与登记原票不符")
            self.account.cancel_order(known.order_id, request=known.request)
        return outstanding

    def state(self):
        """分开报告本地禁止写出、持久停单和自动意图限制。"""
        sw = self.account.kill_switch
        return dict(
            environment=self.account.manifest.environment,
            sequence=sw.sequence(),
            armed=self.account.armed,
            pending_persistence=bool(self.pending_stop) or self.review_stop_pending,
            manual_pending=bool(self.pending_orders),
            review_error=self.review_error,
            halted=sw.blocked or sw.status().state == "halted",
            paused=self.paused,
            revision=self.revision,
        )

    def receipt(self, identity):
        """持久化等待期间可查本机否决，进程重启后只返回持久事实。"""
        with self.control_lock:
            if identity in self.pending_orders:
                return dict(self.pending_orders[identity][1])
            if identity in self.pending_stop:
                return dict(self.pending_stop[identity][1])
        with closing(sqlite3.connect(self.account.database)) as db:
            row = db.execute(
                "SELECT receipt FROM broker_commands WHERE id=?", (identity,)
            ).fetchone()
            if not row:
                raise ValueError("无此指令")
            return json.loads(row[0])

    def _save(self, receipt):
        """保存分步结果，未收到终态的订单仍由原会话核对。"""
        with closing(sqlite3.connect(self.account.database)) as db, db:
            db.execute(
                "UPDATE broker_commands SET receipt=? WHERE id=?",
                (json.dumps(receipt), receipt["id"]),
            )
        return receipt

    def execute(self, cmd, accepted=None):
        """重投只查询，先保存指令再执行任何券商动作。"""
        account = self.account
        profile = account.manifest
        if (
            not profile.writable
            or not account.writer_held
            or (
                not account.armed
                and cmd.id not in self.known
                and cmd.action not in {"halt", "pause", "abort", "cancel"}
            )
        ):
            raise PermissionError("只读账户")
        received = monotonic_ns()
        terms = cmd.model_dump_json()
        receipt = dict(
            id=cmd.id,
            action=cmd.action,
            environment=profile.environment,
            received_ns=received,
            state="accepted",
            orders=[],
            targets={},
        )
        # 同一身份只允许一次本机否决。取回执不等待正在持锁的报表事务。
        local = ordinary = None
        with self.control_lock:
            if cmd.id in self.pending_orders:
                original, stage = self.pending_orders[cmd.id]
                if terms != original:
                    raise ValueError("指令身份与原条款冲突")
                return dict(stage)
            if cmd.id in self.pending_stop:
                original, stage = self.pending_stop[cmd.id]
                if terms != original:
                    raise ValueError("指令身份与原条款冲突")
                return dict(stage)
            if cmd.id not in self.known:
                if account.clock.now() >= cmd.deadline:
                    raise ValueError("指令已过期")
                self.known.add(cmd.id)
                if cmd.action == "halt":
                    account.kill_switch.inhibit()
                    receipt["inhibited_ns"] = monotonic_ns()
                    local = dict(
                        receipt,
                        state="inhibited",
                        halted=True,
                        pending_persistence=True,
                        paused=self.paused,
                        revision=self.revision,
                    )
                    self.pending_stop[cmd.id] = (terms, local)
                elif cmd.action in {"buy", "sell", "replace", "cancel"}:
                    ordinary = dict(
                        receipt,
                        pending_persistence=True,
                        paused=self.paused,
                        revision=self.revision,
                        halted=True if account.kill_switch.blocked else None,
                    )
                    self.pending_orders[cmd.id] = (terms, ordinary)
        if local and accepted:
            accepted(dict(local))
            accepted = None
        try:
            if ordinary and accepted:
                # 磁盘忙时也能按原号查受理。未知停单状态不得报告为可交易。
                state = self.state()
                with self.control_lock:
                    ordinary.update(state, pending_persistence=True)
                accepted(dict(ordinary))
                accepted = None
            with closing(sqlite3.connect(account.database)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute(
                    "SELECT operator,terms,receipt FROM broker_commands WHERE id=?",
                    (cmd.id,),
                ).fetchone()
                if prior:
                    if prior[:2] != (profile.operator, terms):
                        raise ValueError("指令身份与原条款冲突")
                    if ordinary:
                        with self.control_lock:
                            self.pending_orders.pop(cmd.id, None)
                    return json.loads(prior[2])
                if not local and account.clock.now() >= cmd.deadline:
                    raise ValueError("指令已过期")
                if cmd.action == "halt" and not local:
                    raise PermissionError("指令身份已被占用，未确认停单")
                db.execute(
                    "INSERT INTO broker_commands VALUES (?,?,?,?)",
                    (cmd.id, profile.operator, terms, json.dumps(receipt)),
                )
        except Exception:
            if local or ordinary:
                with self.control_lock:
                    (local or ordinary).update(state="persistence_failed")
            raise
        receipt["persisted_ns"] = monotonic_ns()
        if ordinary:
            with self.control_lock:
                ordinary.update(
                    pending_persistence=False, persisted_ns=receipt["persisted_ns"]
                )
        try:
            must_pause = (
                cmd.action in {"pause", "flatten"}
                or cmd.action == "trim"
                and cmd.resume
                or cmd.action in {"sell", "trim"}
                and getattr(self, "link", None) is not None
            )
            if must_pause:
                receipt["was_paused"] = self.paused
                receipt["pause_revision"] = self._change(True)
            elif cmd.action in {"buy", "sell", "cancel", "replace", "trim"} and getattr(
                self, "link", None
            ):
                self._change(self.paused)
            if accepted:
                accepted(dict(receipt, **self.state()))
            if cmd.action == "halt":
                account.kill_switch.halt(
                    cmd.reason or "account_direct_stop",
                    operator=profile.operator,
                    explicit=True,
                    command_id=cmd.id,
                )
                with self.control_lock:
                    self.pending_stop.pop(cmd.id, None)
                receipt.update(state="halted", **self.state())
                self._save(receipt)
                if self.mutex.acquire(blocking=False):
                    try:
                        receipt["uncontrolled"] = self._cancel_ordinary()
                    finally:
                        self.mutex.release()
                else:
                    receipt["cancel_pending"] = True
            elif cmd.action == "abort":
                if (
                    not cmd.target
                    or cmd.target == cmd.id
                    or cmd.target not in self.known
                ):
                    raise ValueError("缺少中止目标")
                self.aborted.add(cmd.target)
                with self.mutex:
                    self._cancel_command(cmd.target, receipt)
                    receipt["state"] = "aborted"
            else:
                with self.mutex:
                    if ordinary:
                        with self.control_lock:
                            self.pending_orders.pop(cmd.id, None)
                    self._perform(cmd, receipt)
                    receipt["returned_ns"] = monotonic_ns()
                    return self._save(receipt)
        except Exception as exc:
            if ordinary:
                with self.control_lock:
                    self.pending_orders.pop(cmd.id, None)
            if local:
                with self.control_lock:
                    local.update(state="persistence_failed")
            if isinstance(exc, PaymentDenied):
                receipt["payment"] = exc.plan
            receipt.update(
                returned_ns=monotonic_ns(),
                state="incomplete",
                error=type(exc).__name__,
                reason=str(exc)
                if isinstance(exc, (ValueError, PermissionError))
                else "核对原委托，禁止重发",
            )
            self._save(receipt)
            raise
        receipt["returned_ns"] = monotonic_ns()
        return self._save(receipt)

    def service_pending(self):
        """后台按原控制号核销延后的普通撤单，不重做任何下单请求。"""
        if not self.mutex.acquire(blocking=False):
            return
        try:
            with closing(sqlite3.connect(self.account.database)) as db:
                rows = db.execute(
                    "SELECT receipt FROM broker_commands WHERE "
                    "json_extract(receipt,'$.cancel_pending')=1"
                ).fetchall()
            for (raw,) in rows:
                receipt = json.loads(raw)
                receipt["uncontrolled"] = self._cancel_ordinary()
                receipt["cancel_pending"] = False
                self._save(receipt)
        finally:
            self.mutex.release()

    def review(self, *, failure=None):
        """策略断开时清理失败或定期复核失败均先停单。恢复复核不会恢复发送。"""
        import logging

        with self.mutex:
            switch = self.account.kill_switch
            if failure is None:
                try:
                    self.refresh()
                    if self.review_error:
                        self.account.require_known_outcomes()
                        self.account.reconcile()
                        if not self.review_stop_pending:
                            self.review_error = None
                except Exception as error:
                    failure = error
            if failure is not None:
                switch.inhibit()
                if not self.review_error:
                    self.review_stop_pending = True
                detail = type(failure).__name__
                if self.review_error != detail:
                    logging.error("账户复核失败 %s", detail)
                self.review_error = detail
            if self.review_stop_pending:
                try:
                    switch.halt("account_review_failed")
                except Exception as error:
                    logging.error("复核故障停单未持久化 %s", type(error).__name__)
                else:
                    self.review_stop_pending = False

    def refresh(self):
        """只读复核已提交的原票和成交。永不重投受理后中断的动作。"""
        with self.mutex:
            self.service_pending()
            with closing(sqlite3.connect(self.account.database)) as db:
                receipts = [
                    json.loads(raw)
                    for (raw,) in db.execute(
                        "SELECT receipt FROM broker_commands WHERE "
                        "json_extract(receipt,'$.state') IN "
                        "('open','partially_filled',"
                        "'pending','awaiting_statements') OR "
                        "json_array_length(receipt,'$.unreconciled')>0"
                    )
                ]
            if not receipts:
                return
            inventory = self.account.reconcile()
            with closing(sqlite3.connect(self.account.database)) as db:
                book = OrderBook(db)
                entries = {}
                for (raw,) in db.execute("SELECT body FROM broker_statement_entries"):
                    entry = json.loads(raw)
                    if entry["kind"] == "fill":
                        entries.setdefault(entry["order_id"], []).append(entry)
            verified = {}
            for receipt in receipts:
                unresolved = []
                statuses = []
                for item in receipt["orders"]:
                    client = item["request"]["client_order_id"]
                    root = book.roots[client]
                    if root not in verified:
                        original = book.current[root]
                        verified[root] = self.account.order_status(
                            original.order_id, original.request
                        )
                    latest = verified[root]
                    statuses.append(latest.model_dump(mode="json"))
                    if latest.filled_quantity:
                        qty = sum(
                            (
                                abs(Decimal(e["quantity"]))
                                for e in entries.get(latest.order_id, ())
                                if e["symbol"] == latest.request.symbol
                                and (Decimal(e["quantity"]) > 0)
                                == (latest.request.side == "buy")
                                and (
                                    book.roots.get(e.get("client_order_id")) == root
                                    or (
                                        self.account.broker.adapter_id == "alpaca"
                                        and not e.get("client_order_id")
                                        and len(book.tickets[latest.order_id]) == 1
                                    )
                                )
                            ),
                            Decimal(0),
                        )
                        if qty != latest.filled_quantity:
                            unresolved.append(client)
                receipt["orders"] = statuses
                receipt["unreconciled"] = unresolved
                if receipt["state"] in {"incomplete", "aborted"}:
                    self._save(receipt)
                    continue
                if unresolved:
                    receipt["state"] = "awaiting_statements"
                elif receipt.get("basket"):
                    self._finish_basket(receipt, inventory)
                elif statuses:
                    receipt["state"] = statuses[0]["state"]
                self._save(receipt)

    def _cancel_command(self, target, receipt):
        """停止目标余量，已成交部分不逆转。"""
        previous = self.receipt(target)
        if previous["action"] not in {"buy", "sell", "replace", "trim", "flatten"}:
            raise ValueError("只能中止原人工委托或组合操作")
        if previous["state"] in {"accepted", "incomplete"} and previous.get(
            "current_client"
        ):
            self.account.require_known_outcomes()
            if not any(
                item["request"]["client_order_id"] == previous["current_client"]
                for item in previous["orders"]
            ):
                raise ValueError("当前原票尚未确认")
        for item in previous["orders"]:
            status = self.status(item["request"]["client_order_id"])
            if status.state in {"open", "partially_filled"}:
                self.account.cancel_order(status.order_id, request=status.request)
                status = self.status(status.request.client_order_id)
            receipt["orders"].append(status.model_dump(mode="json"))
            if status.state in {"open", "partially_filled"}:
                raise ValueError("撤单仍待核对")
        if previous["state"] in {
            "pending",
            "partially_filled",
            "open",
            "awaiting_statements",
        }:
            previous.update(
                state="aborted",
                orders=receipt["orders"],
                unreconciled=[
                    o["request"]["client_order_id"]
                    for o in receipt["orders"]
                    if Decimal(o["filled_quantity"])
                ],
            )
            self._save(previous)
            self.refresh()
        receipt["target_state"] = self.receipt(target)["state"]

    def status(self, client):
        """原号只读查询可核销已发未回的委托和撤单。未证实的结果继续占用。"""
        account = self.account
        phase = account.submission_phase(client)
        if phase == "retired_before_send":
            return account.recorded_submission(client)
        if phase == "unknown":
            account.inventory()
            account.reconcile_submission(client)
        with closing(sqlite3.connect(account.database)) as db:
            book = OrderBook(db)
            if client not in book.roots:
                raise ValueError("未核单请先按原身份核对")
            root = book.roots[client]
            order = book.current[root]
            key, _ = book.cancellation(db, root)
            cancel = db.execute(
                "SELECT 1 FROM broker_cancellations WHERE order_id=? "
                "AND result IS NULL",
                (key,),
            ).fetchone()
            waiting = [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT receipt FROM broker_commands WHERE "
                    "json_extract(receipt,'$.current_client')=? "
                    "AND json_extract(receipt,'$.state') IN ('incomplete','accepted')",
                    (client,),
                )
            ]
        if cancel:
            account.inventory()
            status = account.reconcile_cancellation(order.order_id, client_id=client)
        else:
            status = account.order_status(order.order_id, order.request)
        for out in waiting:
            if out["action"] == "cancel" and status.state not in {"filled", "canceled"}:
                continue
            if out["action"] != "cancel" and status.request.client_order_id != client:
                continue
            if not any(
                o["request"]["client_order_id"] == status.request.client_order_id
                for o in out["orders"]
            ):
                out["orders"].append(status.model_dump(mode="json"))
            out["phase"] = "reconciled"
            out["state"] = "pending" if out.get("basket") else status.state
            if status.filled_quantity:
                out.setdefault("unreconciled", []).append(client)
            self._save(out)
        return status

    def _require_settled(self, identity):
        """恢复前从券商原票核对人工指令、成交和组合目标，禁止跳过未决责任。"""
        self.refresh()
        self.account.require_known_outcomes()
        with self.control_lock:
            if self.pending_orders or self.pending_stop:
                raise PermissionError("仍有等待落账的指令")
        with closing(sqlite3.connect(self.account.database)) as db:
            if db.execute(
                "SELECT 1 FROM broker_commands WHERE id!=? AND ("
                "json_extract(receipt,'$.state') IN "
                "('accepted','open','partially_filled','pending',"
                "'awaiting_statements') "
                "OR json_array_length(receipt,'$.unreconciled')>0) LIMIT 1",
                (identity,),
            ).fetchone():
                raise PermissionError("仍有未核实指令或成交流水")

    def _perform(self, cmd, out):
        """仅按冻结时点和即时签收的原始授权办理。"""
        account = self.account
        if self.account.clock.now() >= cmd.deadline:
            raise ValueError("执行时指令已过期")
        if cmd.action == "enable":
            expected_epoch = account.kill_switch.epoch
            if self.review_error or getattr(self, "closing", False):
                raise PermissionError("账户复核故障或正在停止")
            if self.pending_stop:
                raise PermissionError("停止请求尚未持久化")
            self._require_settled(cmd.id)
            if self.paused:
                self._change(True)
            account.enable(cmd.sequence, expected_epoch=expected_epoch)
            out.update(state="enabled", **self.state())
            return
        if cmd.action in {"pause", "continue"}:
            if cmd.action == "continue" and (
                not self.paused
                or cmd.sequence != self.revision
                or self.state()["halted"]
            ):
                raise PermissionError("自动意图恢复依据已失效")
            if cmd.action == "pause":
                out["uncontrolled"] = self._cancel_ordinary(only_strategy=True)
            else:
                self._require_settled(cmd.id)
                account.verified_protection()
                if self.state()["halted"] or account.clock.now() >= min(
                    cmd.deadline, account.manifest.expires_at
                ):
                    raise PermissionError("核对期间账户停单或授权到期")
                self._change(False, cmd.sequence)
            out.update(state="controlled", **self.state())
            return
        if cmd.action in {"cancel", "replace"}:
            original = self.status(cmd.target)
            req = original.request
            if cmd.action == "cancel":
                out["current_client"] = cmd.target
                self._save(out)
                account.cancel_order(original.order_id, request=req)
                status = self.status(cmd.target)
                out.update(state=status.state, orders=[status.model_dump(mode="json")])
                if status.filled_quantity:
                    out["unreconciled"] = [status.request.client_order_id]
                return
            if (
                not account.broker.capabilities().order_modification
                or not cmd.price
                or req.order_type != "limit"
                or original.state not in {"open", "partially_filled"}
            ):
                raise ValueError("仅能修改当前开放限价单")
            self._submit(
                cmd,
                out,
                req.symbol,
                req.side,
                cmd.quantity or req.quantity,
                cmd.price,
                original,
            )
            return
        if cmd.position_id is not None:
            if (
                account.broker.adapter_id != "mt5"
                or cmd.action != "sell"
                or cmd.price is not None
                or not cmd.symbol
                or not cmd.quantity
            ):
                raise ValueError("按票市价减仓需要标的、原票和数量")
            self._submit(cmd, out, cmd.symbol, cmd.action, cmd.quantity, None)
            return
        if cmd.action in {"buy", "sell"}:
            if not cmd.symbol or not cmd.price or not cmd.quantity:
                raise ValueError("需要标的、数量与限价")
            self._submit(cmd, out, cmd.symbol, cmd.action, cmd.quantity, cmd.price)
            return
        self._basket(cmd, out)

    def _submit(self, cmd, out, symbol, side, qty, price, original=None):
        """原单在客户端调用前落盘。部分成交、撤中成交均按回执核实。"""
        a = self.account
        if cmd.id in self.aborted:
            out["state"] = "aborted"
            return
        if a.clock.now() >= cmd.deadline:
            raise PermissionError("指令已过期")
        ref = (
            "manual-"
            + hashlib.sha256(
                json.dumps([cmd.id, symbol, len(out["orders"])]).encode()
            ).hexdigest()[: 24 if a.broker.adapter_id == "mt5" else 36]
        )
        reduce = side == "sell" or cmd.action in {"trim", "flatten"}
        if original:
            reduce = original.request.reduce_only
        if a.broker.adapter_id == "alpaca" and reduce:
            # 仅限已验证的净多头模拟账户。该券商没有原子只减仓语义。
            snap, positions, orders = a.inventory()
            held = sum(
                (p.quantity for p in positions if p.symbol == symbol), Decimal(0)
            )
            if (
                side != "sell"
                or held < qty
                or orders
                or a.limits.allow_equity_short
                or a.manifest.environment != "paper"
            ):
                raise PermissionError("当前账户不能验证可卖余量")
        req = BrokerOrderRequest(
            client_order_id=ref,
            symbol=symbol,
            quantity=qty,
            side=side,
            order_type="market" if cmd.position_id else "limit",
            position_id=cmd.position_id,
            limit_price=price,
            reduce_only=reduce,
            submit_before=cmd.deadline,
            replaces_order_id=original.order_id if original else None,
            original_client_id=(
                original.request.original_client_id or original.request.client_order_id
            )
            if original
            else None,
        )
        with closing(sqlite3.connect(a.database)) as db, db:
            db.execute(
                "INSERT INTO broker_manual_actions VALUES (?,?,?,?)",
                (ref, cmd.id, a.clock.now().isoformat(), req.model_dump_json()),
            )
            out["current_client"] = ref
            db.execute(
                "UPDATE broker_commands SET receipt=? WHERE id=?",
                (json.dumps(out), cmd.id),
            )
        try:
            status = a.submit_order(
                req,
                allow_halted_reduction=reduce,
                withdrawn=lambda: cmd.id in self.aborted,
            )
        except EvidenceChanged:
            if (
                cmd.id not in self.aborted
                or a.submission_phase(ref) != "retired_before_send"
            ):
                raise
            out.update(state="aborted", phase="retired_before_send")
            return
        out["orders"].append(status.model_dump(mode="json"))
        out.update(state=status.state)
        if status.filled_quantity:
            out.setdefault("unreconciled", []).append(ref)
        if out.get("basket"):
            self._save(out)

    def _basket(self, cmd, out):
        """以原始持仓固定整股目标。所有成交前扣除同方向可能占用，余量不滚动减半。"""
        account = self.account
        if not cmd.prices or any(v <= 0 for v in cmd.prices.values()):
            raise ValueError("组合需要明确限价")
        if cmd.action == "trim" and (cmd.fraction is None) == (cmd.floor is None):
            raise ValueError("指定本次减仓比例或整户下限之一")
        if cmd.action == "flatten":
            out["uncontrolled"] = self._cancel_ordinary(
                scope={cmd.symbol} if cmd.symbol else None
            )
        elif cmd.resume:
            out["uncontrolled"] = self._cancel_ordinary(only_strategy=True)
        link = getattr(self, "link", None)
        if link:
            manifest = link.session.manifest
            out["automatic_generation"] = [
                manifest.release_id,
                link.session.registry.control(manifest.deployment_id)["revision"],
            ]
        out["control_sequence"] = account.kill_switch.sequence()
        out["basket"] = True
        out["whole_account"] = cmd.action == "flatten" and not cmd.symbol
        out["resume_before"] = (
            cmd.deadline.isoformat() if cmd.resume and cmd.action == "trim" else None
        )
        snapshot, positions, orders = account.inventory()
        if snapshot.account_mode != "netting":
            raise ValueError("组合减仓要求净持仓账户")
        held = {p.symbol: p.quantity for p in positions if p.quantity}
        if cmd.action == "flatten":
            scope = (
                {cmd.symbol}
                if cmd.symbol
                else set(held) | {v.request.symbol for v in orders}
            )
            if not scope <= cmd.prices.keys():
                raise ValueError("清仓范围缺少限价")
            portion = Decimal(1)
        else:
            scope = set(cmd.prices)
            portion = cmd.fraction
            if cmd.floor is not None:
                values = {p.symbol: p.market_value for p in positions}
                if (
                    len(values) != len(positions)
                    or any(p.valuation_currency != snapshot.currency for p in positions)
                    or any(v is None or v <= 0 for v in values.values())
                    or orders
                    or not scope <= held.keys()
                ):
                    raise ValueError("同比例减仓缺少完整估值或存在委托")
                portion = min(
                    Decimal(1),
                    max(
                        Decimal(0),
                        (sum(values.values()) - cmd.floor * snapshot.equity)
                        / sum(values[k] for k in scope),
                    ),
                )
        for symbol in sorted(scope):
            qty = held.get(symbol, Decimal(0))
            step = account.broker.symbol_spec(symbol).volume_step
            units = (abs(qty) * portion / step).to_integral_value(
                rounding=ROUND_DOWN
            ) * step
            out["targets"][symbol] = str(qty - (units if qty > 0 else -units))
        out["initial"] = {symbol: str(held.get(symbol, 0)) for symbol in scope}
        self._save(out)
        for symbol, target in out["targets"].items():
            _, positions, orders = account.inventory()
            current = sum(
                (p.quantity for p in positions if p.symbol == symbol), Decimal(0)
            )
            if any(v.request.symbol == symbol for v in orders) or current != held.get(
                symbol, 0
            ):
                out.setdefault("pending", []).append(symbol)
                continue
            change = Decimal(target) - current
            if change:
                self._submit(
                    cmd,
                    out,
                    symbol,
                    "buy" if change > 0 else "sell",
                    abs(change),
                    cmd.prices[symbol],
                )
        out["state"] = "pending"
        self._save(out)
        self.refresh()
        out.update(self.receipt(cmd.id))

    def _finish_basket(self, out, result):
        """只有原指令的逐笔、终态和实际持仓三方一致才可完成，不追补外部成交。"""
        from datetime import datetime

        orders = out["orders"]
        targets = out["targets"]
        current = result["positions"]
        scope = set(targets)
        full = out["action"] == "flatten" and out.get("whole_account", False)
        if (
            any(full or o["request"]["symbol"] in scope for o in result["orders"])
            or full
            and any(Decimal(v) for v in current.values())
            or any(o["state"] not in {"filled", "canceled"} for o in orders)
        ):
            out["state"] = "pending"
            return
        for symbol, target in targets.items():
            delta = sum(
                (
                    Decimal(order["filled_quantity"])
                    * (1 if order["request"]["side"] == "buy" else -1)
                    for order in orders
                    if order["request"]["symbol"] == symbol
                ),
                Decimal(0),
            )
            if Decimal(current.get(symbol, 0)) != Decimal(target) or Decimal(
                out["initial"][symbol]
            ) + delta != Decimal(target):
                out["state"] = "pending"
                return
        out["state"] = "completed"
        account = self.account
        if (
            out.get("resume_before")
            and account.clock.now() < datetime.fromisoformat(out["resume_before"])
            and not out.get("was_paused")
            and self.revision == out.get("pause_revision")
            and not out.get("uncontrolled")
            and not result["orders"]
            and out["id"] not in self.aborted
            and account.kill_switch.sequence() == out["control_sequence"]
            and not self.state()["halted"]
        ):
            account.require_known_outcomes()
            link = getattr(self, "link", None)
            if link:
                manifest = link.session.manifest
                life = link.session.registry.control(manifest.deployment_id)
                expires = manifest.execution_policy.authorization_expires_at
                if (
                    life["state"] != "active"
                    or not link.session.armed
                    or expires
                    and account.clock.now() >= expires
                    or out.get("automatic_generation")
                    != [manifest.release_id, life["revision"]]
                ):
                    return
            elif "automatic_generation" in out:
                return
            if account.clock.now() >= account.manifest.expires_at:
                return
            self._change(False, out["pause_revision"])
            out["resumed"] = True
