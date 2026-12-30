"""策略与账户所有者之间的窄接口。账户保留连接、全户控制和核验，策略只持本代决策能力。"""

import json
import secrets
import socket
import sqlite3
from contextlib import closing

from requests import RequestException

from qrs.brokers.contracts import BrokerOrderRequest
from qrs.brokers.orders.identity import OrderBook

from .broker_runtime import BrokerDeploymentSession


class StrategyLink:
    """由受管运行器装配的策略通道。只接收已写入本代日志的自动请求，断开不会关账户。"""

    def __init__(self, control, manifest, journal):
        """按同一账户、正式登记和硬限额装配，不打开第二个券商连接。"""
        account = control.account
        profile = account.manifest
        if (
            not account.armed
            or not account.writer_held
            or manifest.account_digest != profile.account_digest
            or manifest.environment != profile.environment
            or manifest.broker != profile.broker
            or manifest.risk_limits != profile.risk_limits
            or not set(manifest.symbols) <= set(profile.symbols)
        ):
            raise PermissionError("自动发布与当前账户、范围或硬限额不符")
        self.control = control
        self.account = account
        self.journal = journal
        self.session = BrokerDeploymentSession(
            account.settings, manifest, broker=account.broker, clock=account.clock
        )
        folder = (
            self.session.registry.directory(manifest.deployment_id)
            / "journals"
            / manifest.release_id
        )
        if (
            self.session.database.resolve() != account.database.resolve()
            or journal.database_path.resolve() != (folder / "events.sqlite3").resolve()
        ):
            raise PermissionError("日志或账本与策略版本不符")
        self.session.kill_switch = account.kill_switch
        self.session.shared_owner = account
        self.session.authorize = self._authorize
        self.session.check_order = self._check_order
        self.session.intervention_guard = self._current
        self.token = None
        self.authority = None
        self.input = self.first_input = None
        self.members = set()
        self.last_attempt = None

    def activate(self, *, recover=None, switch_from=None):
        """首次或换代沿用发布交接，恢复必须由受管方装配而非调用者声明成功。"""
        with self.control.mutex:
            if self.control.paused or getattr(self.control, "link", None) is not None:
                raise PermissionError("仍有暂停或旧代会话")
            with closing(sqlite3.connect(self.account.database)) as db:
                if (
                    db.execute("SELECT 1 FROM active_sender WHERE id=1").fetchone()
                    and not recover
                ):
                    raise PermissionError("已有发布须核验检查点及原有责任")
            self.session.arm(confirm=True, recover=recover, switch_from=switch_from)
            self.control.link = self

    def _stamp(self, *, allow_skip=False):
        """账户停单、手工干预和部署生命周期均使旧输入失效。"""
        state = self.control.state()
        lifecycle = self.session.registry.control(self.session.manifest.deployment_id)
        if (
            not self.account.armed
            or self.account.closing
            or self.control.link is not self
            or not self.account.writer_held
            or lifecycle["state"] != "active"
        ):
            raise PermissionError("自动交易未启用")
        if (
            state["manual_pending"]
            or state["pending_persistence"]
            or state["paused"]
            or state["halted"]
        ):
            if allow_skip:
                return None
            raise PermissionError("自动交易未启用")
        return state["revision"], state["sequence"], lifecycle["revision"]

    def snapshot(self, *, allow_skip=False):
        """发放一次性输入身份。确认期间有控制变更则丢弃整份输入。"""
        with self.control.mutex:
            self.token = None
            before = self._stamp(allow_skip=allow_skip)
            if before is None:
                return dict(
                    token=None,
                    reason="manual_pause"
                    if self.control.paused
                    else "manual_intervention",
                )
            facts = self.account.reconcile()
            if before != self._stamp(allow_skip=allow_skip):
                if allow_skip:
                    return dict(token=None, reason="manual_intervention")
                raise PermissionError("账户控制已变化")
            self.input = self.journal.latest_event("deployment_input")
            if self.authority != before or self.first_input is None:
                self.first_input = self.input
            self.authority = before
            self.token = secrets.token_hex(20)
            return dict(token=self.token, account=facts)

    def _current(self, request):
        """券商最后可撤回点再核对本地干预代，停单由同一账户开关另行裁决。"""
        with self.control.control_lock:
            if (
                self.control.link is not self
                or self.control.paused
                or self.control.pending_orders
                or not self.authority
                or self.control.revision != self.authority[0]
            ):
                raise PermissionError("自动决策已被干预撤回")

    def _check_order(self, request, **kwargs):
        """自动操作核对最后一次余额快照的实际账户，并始终执行完整的自动风控。"""
        from qrs.brokers.accounts.direct import verified_identity
        from qrs.brokers.risk.limits import check_broker_order

        verified_identity(
            self.account.broker,
            kwargs["snapshot"],
            self.account.manifest.account_digest,
        )
        return check_broker_order(request, **kwargs)

    def _authorize(self, request, now):
        """授权只对自动调用有效，不接受用户身份字段和旧代计划。"""
        m = self.session.manifest
        self.session._authorize_order(request, now)
        if (
            self.authority != self._stamp()
            or request.symbol not in m.symbols
            or request.quantity > self.account.manifest.quantity_limit
            or now >= self.account.manifest.expires_at
        ):
            raise PermissionError("本代策略授权已失效")

    def submit(self, token, decision, request):
        """客户端只能引用本发布稳定决策和原始请求，禁止修改其他来源订单。"""
        with self.control.mutex:
            if not token or token != self.token or self._stamp() != self.authority:
                raise PermissionError("已过时的策略决策")
            self.token = None
            payload = self.journal.latest_payload("vnpy_submission")
            if (
                not decision
                or not payload
                or payload["decision_id"] != decision
                or payload["release_id"] != self.session.manifest.release_id
                or payload["client_id"] != request.client_order_id
                or payload["request"] != request.model_dump(mode="json")
                or not request.submit_before
            ):
                raise PermissionError("缺少本发布限时决策依据")
            if (
                request.replaces_order_id
                and request.original_client_id not in self.members
            ):
                raise PermissionError("策略不能修改其他来源委托")
            with closing(sqlite3.connect(self.account.database)) as db:
                if db.execute(
                    "SELECT 1 FROM broker_manual_actions WHERE client_id=?",
                    (request.client_order_id,),
                ).fetchone():
                    raise PermissionError("策略订单引用与人工指令冲突")
            # 已核验的本次请求允许查发送阶段，取得原票后才可撤改。
            self.last_attempt = request.client_order_id
            status = self.session.submit_order(
                request, allow_halted_reduction=request.reduce_only
            )
            self.members.add(request.client_order_id)
            return status

    def close(self):
        """断线即撤销自动提交，只清理本策略未成普通单，保留保护与账户操作。"""
        with self.control.mutex:
            self.token = None
            if getattr(self.control, "link", None) is not self:
                return
            self.control.link = None
            self.session.disconnect()
            with closing(sqlite3.connect(self.account.database)) as db:
                book = OrderBook(db)
            for order in self.account.broker.open_orders():
                root = book.roots.get(order.request.client_order_id)
                if root not in self.members:
                    continue
                req = book.current[root].request
                if not req.reduce_only and req.order_type != "stop":
                    self.account.cancel_order(order.order_id, request=req)

    def require_protected_exit(self, prior, token):
        """只允许本次有效决策中有后续退出安排的保护撤销。过期连接不能撤动原保护。"""
        from qrs.brokers.orders.intent import OrderIntent

        if (
            not token
            or token != self.token
            or not self.first_input
            or not self.input
            or self.authority != self._stamp()
            or self.journal.latest_event("deployment_input") != self.input
            or self.journal.event("complete:" + self.input.payload["event_id"])
        ):
            raise PermissionError("缺少本次撤保护的授权")
        original = prior.request
        now = self.account.clock.now()
        actions = []
        for event in self.journal.iter_kind_events(
            {"vnpy_action"}, after_sequence=self.first_input.sequence
        ):
            item = event.payload
            if item["action"]["symbol"] != original.symbol:
                continue
            intent = OrderIntent.model_validate(item["action"])
            if not (
                intent.reduce_only
                and intent.side == original.side
                and intent.effective_at <= now < intent.expires_at
            ):
                continue
            decision = self.journal.event("decision:" + item["decision_id"])
            if (
                not decision
                or not self.first_input.sequence < decision.sequence < event.sequence
                or decision.payload.get("release_id")
                != self.session.manifest.release_id
            ):
                raise PermissionError("撤保护缺少有效决策")
            actions.append(intent)
        cancels = {
            a.client_order_id
            for a in actions
            if a.action == "cancel"
            and a.target_client_order_id == original.client_order_id
        }
        exits = [
            a
            for a in actions
            if a.action == "submit"
            and a.order_type in {"market", "limit"}
            and not a.condition
            and cancels.intersection(a.after_client_order_ids)
        ]
        if len(cancels) != 1 or len(exits) != 1:
            raise PermissionError("保护单须有明确撤销决策与对应退出")
        current = self.account.verified_protection(allow_manual=True).get(
            prior.order_id
        )
        if (
            not current
            or current[1].request != original
            or exits[0].quantity != original.quantity - current[1].filled_quantity
        ):
            raise PermissionError("保护余量已经变化")
        at = self.account.clock.now()
        expires = self.session.manifest.execution_policy.authorization_expires_at
        if expires and at >= expires:
            raise PermissionError("撤保护授权已过期")
        self._authorize(exits[0].to_broker_request(at), at)

    def _verify_deferred(self, decision, request):
        """跨批动作仅可兑现本连接、同一干预代内已经冻结的原始指令。"""
        from qrs.brokers.orders.intent import OrderIntent

        action = self.journal.event("action:" + request.client_order_id)
        if (
            not action
            or action.kind != "vnpy_action"
            or not decision.sequence < action.sequence < self.input.sequence
            or "decision:" + str(action.payload["decision_id"]) != decision.event_id
        ):
            raise PermissionError("缺少原决策的跨批动作")
        intent = OrderIntent.model_validate(action.payload["action"])
        expected = intent.to_broker_request(self.account.clock.now())
        if intent.action == "replace":
            client = intent.target_client_order_id
            prior = self.session.recorded_submission(client)
            if client not in self.members or not prior:
                raise PermissionError("跨批修改缺少本代原单")
            expected = expected.model_copy(
                update={
                    "replaces_order_id": prior.order_id,
                    "original_client_id": prior.request.original_client_id or client,
                }
            )
        if intent.action == "cancel" or expected != request:
            raise PermissionError("跨批动作与原始指令不符")

    def _intent(self, row):
        """每张票都须有本代决策和新输入凭据，批内只转交同一代的下一张凭据。"""
        with self.control.mutex:
            submission = self.journal.latest_event("vnpy_submission")
            entry = submission.payload if submission else {}
            decision = entry.get("decision_id")
            event = self.journal.event("decision:" + str(decision))
            if (
                not event
                or not self.input
                or not submission
                or not self.first_input
                or event.sequence <= self.first_input.sequence
                or submission.sequence <= max(event.sequence, self.input.sequence)
                or self.journal.latest_event("deployment_input") != self.input
                or self.journal.event("complete:" + self.input.payload["event_id"])
                or event.payload.get("release_id") != self.session.manifest.release_id
            ):
                raise PermissionError("缺少本发布决策原件")
            request = BrokerOrderRequest.model_validate(row["request"])
            if event.sequence < self.input.sequence:
                self._verify_deferred(event, request)
            order = self.submit(row["token"], decision, request)
            self.token = secrets.token_hex(20)
            return dict(token=self.token, order=order.model_dump(mode="json"))

    def serve(self, channel: socket.socket, *, attached=False):
        """受管方只将此专用描述符传给已核验子进程。外部进程无权切换到人工协议。"""
        try:
            with channel, channel.makefile("rb") as stream:
                self.channel = channel
                if attached:
                    channel.sendall(
                        json.dumps(dict(ok=True, result=True)).encode() + b"\n"
                    )
                while raw := stream.readline(65537):
                    if not raw.endswith(b"\n") or len(raw) > 65536:
                        raise ValueError("策略消息不完整")
                    row = json.loads(raw)
                    try:
                        if row == {"action": "snapshot"}:
                            result = self.snapshot(allow_skip=attached)
                        elif (
                            attached
                            and row.get("action") == "intent"
                            and set(row) == {"action", "token", "request"}
                        ):
                            result = self._intent(row)
                        elif attached:
                            from .attached import query

                            result = query(self, row)
                        elif (
                            set(row) == {"action", "token", "decision", "request"}
                            and row["action"] == "submit"
                        ):
                            result = self.submit(
                                row["token"],
                                row["decision"],
                                BrokerOrderRequest.model_validate(row["request"]),
                            ).model_dump(mode="json")
                        else:
                            raise PermissionError("策略通道只接受自身决策")
                        reply = dict(ok=True, result=result)
                    except (
                        PermissionError,
                        ValueError,
                        ConnectionError,
                        TimeoutError,
                        RequestException,
                    ) as exc:
                        # 仅回传错误类型，保留本代通道供策略核对原请求的提交阶段。
                        reply = dict(ok=False, error=type(exc).__name__)
                    channel.sendall(json.dumps(reply).encode() + b"\n")
        finally:
            self.close()
