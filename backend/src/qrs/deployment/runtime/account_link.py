"""策略与账户所有者之间的窄接口。账户保留连接、全户控制和核验，策略只持本代决策能力。"""

import json
import secrets
import socket
import sqlite3
from contextlib import closing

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
        self.session.intervention_guard = self._current
        self.token = None
        self.authority = None
        self.members = set()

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

    def _stamp(self):
        """账户停单、手工干预和部署生命周期均使旧输入失效。"""
        state = self.control.state()
        lifecycle = self.session.registry.control(self.session.manifest.deployment_id)
        if (
            not self.account.armed
            or self.account.closing
            or self.control.link is not self
            or not self.account.writer_held
            or state["paused"]
            or state["halted"]
            or lifecycle["state"] != "active"
        ):
            raise PermissionError("自动交易未启用")
        return state["revision"], state["sequence"], lifecycle["revision"]

    def snapshot(self):
        """发放一次性输入身份。确认期间有控制变更则丢弃整份输入。"""
        with self.control.mutex:
            before = self._stamp()
            facts = self.account.reconcile()
            if before != self._stamp():
                raise PermissionError("账户控制已变化")
            self.authority = before
            self.input = self.journal.latest_event("deployment_input")
            self.token = secrets.token_hex(20)
            return dict(token=self.token, account=facts)

    def _current(self, request):
        """券商最后可撤回点再核对本地干预代，停单由同一账户开关另行裁决。"""
        with self.control.control_lock:
            if (
                self.control.link is not self
                or self.control.paused
                or not self.authority
                or self.control.revision != self.authority[0]
            ):
                raise PermissionError("自动决策已被干预撤回")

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

    def _intent(self, row):
        """每张票都须有本代决策和新输入凭据，批内只转交同一代的下一张凭据。"""
        with self.control.mutex:
            entry = self.journal.latest_payload("vnpy_submission") or {}
            decision = entry.get("decision_id")
            event = self.journal.event("decision:" + str(decision))
            if (
                not event
                or not self.input
                or event.sequence <= self.input.sequence
                or self.journal.latest_event("deployment_input") != self.input
                or self.journal.event("complete:" + self.input.payload["event_id"])
                or event.payload.get("release_id") != self.session.manifest.release_id
            ):
                raise PermissionError("缺少本发布决策原件")
            order = self.submit(
                row["token"],
                decision,
                BrokerOrderRequest.model_validate(row["request"]),
            )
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
                            result = self.snapshot()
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
                    except (PermissionError, ValueError) as exc:
                        reply = dict(ok=False, error=type(exc).__name__)
                    channel.sendall(json.dumps(reply).encode() + b"\n")
        finally:
            self.close()
