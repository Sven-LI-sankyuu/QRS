"""账户常驻入口。优先处理本机控制，独立消费网关与策略回报，停止策略不终止托管。"""

import json
import os
import select
import signal
import socket
import struct
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .account import Account, Denied
from .binding import sender
from .channel import close_child, receive, run_child, send
from .contracts import Frame, OrderIntent, Sale
from .journal import Journal, as_bytes
from .ledger import Ledger
from .market import availability
from .paper import PaperLink
from .query import view
from .release import identity, resolve, verify
from .worker import StrategyFault, Worker


def utc():
    """外部账户使用实际时钟。"""
    return datetime.now(UTC)


def external_broker(plan, resources):
    """外部核验和交易使用同一薄适配器。创建连接不获取发送权。"""
    if plan.scope.broker == "alpaca":
        from .alpaca import Alpaca

        return Alpaca(plan, resources)
    if plan.scope.broker == "ibkr":
        from .ibkr import Interactive

        return Interactive(plan, resources)
    raise PermissionError("独立核验仅适用于外部账户")


def _check_custody(account, plan, resources, *, previous=None):
    """盈透带仓换版保留证券、合约编号和底仓性质。允许更换无仓候选。"""
    if plan.scope.broker != "ibkr" or not account.net():
        return
    if previous is None:
        # 冷启动也须在连接新网关前核清原仓。旧清单仅用于确认身份。
        digest = account.release
        previous, _ = identity(resources.root / "releases" / digest, digest)
    if (
        previous.scope != account.scope
        or not previous.gateway
        or not plan.gateway
        or any(
            lot.qty
            and (
                lot.symbol not in plan.scope.symbols
                or (lot.role == "base") != (lot.symbol in plan.scope.base_symbols)
                or previous.gateway.contracts.get(lot.symbol)
                != plan.gateway.contracts[lot.symbol]
            )
            for lot in account.positions.values()
        )
    ):
        raise Denied("换版须保留原仓范围、底仓性质与原合约身份")


def _validation_state(plan, resources):
    """检查已建账账户时使用已提交的消费进度。纯行情发布只核配置。"""
    if (plan.gateway and plan.gateway.market_only) or not resources.ledger.exists():
        return plan.initial_state(), dict(source="configuration")
    with closing(Journal(resources.ledger, readonly=True)) as journal:
        a = Ledger(journal)
        s = plan.scope
        if (
            not a.snapshot
            or not a.scope
            or (a.scope.broker, a.scope.environment, a.scope.account)
            != (s.broker, s.environment, s.account)
        ):
            raise Denied("预检账本身份或开账依据不符")
        _check_custody(a, plan, resources)
        state = a.strategy_state(s.strategy)
        flow = a.feedback[s.strategy]
        return state, dict(
            source="ledger",
            release=a.release,
            sequence=journal.sequence,
            consumed=flow.cursor,
            total=len(flow.items),
        )


class Service:
    """任意时刻只有账户进程能接触券商连接和私有执行凭据。"""

    def __init__(self, folder, plan, resources):
        """建立独立消息端点，未接管前不绑定。"""
        self.folder = folder
        self.plan = plan
        self.r = resources
        self.simulated = plan.scope.broker == "paper_sim"
        self.now = plan.scope.start
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.worker = None
        self.child = None
        self.broker = None
        self.a = None
        self.failures = 0
        self.done = False
        self.frame_epoch = None
        self.poll_after = None if self.simulated else 0
        self.clients = []
        self.pending_sample = None
        self.feed_reply = None
        self.change_reply = None
        self.manual_reply = None
        self.retry_after = 0
        self.defer = []
        self.stopping = False

    def clock(self):
        """只有本地撮合接受显式推进的时钟。"""
        return self.now if self.simulated else utc()

    def start(self, action, bind, operator):
        """先核实身份、未结写入和完整账户，再启动没有人工权限的策略。"""
        s = self.plan.scope
        create = action in {"claim", "restore"}
        ledger = Journal() if create else Journal(self.r.ledger)
        # 连接外部目标前核实恢复版本，管家不能代为换版。
        self.a = a = Account(ledger, self.clock, None)
        if action == "resume" and (a.release != self.folder.name or a.scope != s):
            raise Denied("自动恢复仅允许已签收的同一发布")
        if action == "upgrade" and (
            a.release == self.folder.name or not a.can_handover(s.symbols)
        ):
            raise Denied("换版须先停单、暂停并核清未决责任和保护范围")
        if action == "upgrade":
            _check_custody(a, self.plan, self.r)
        if self.simulated:
            self.child, sock = run_child(
                self.folder,
                "paper",
                path=str(self.r.venue),
                create=create,
            )
            self.broker = PaperLink(
                sock, (s.broker, s.environment, s.account), self.clock
            )
        else:
            self.broker = external_broker(self.plan, self.r)
            self.broker.connect()
        a.transport = self.broker
        if not create and self.simulated:
            self.now = max(self.now, a.snapshot.at, self.broker.last_at, a.last_at)
            a.mark()
        a.prepare(s, self.folder.name)
        if self.simulated and create:
            ns, facts, snapshot = self.broker.read(open=True)
        else:
            ns, facts, snapshot = self.broker.refresh(a)
        a.mark(ns)
        a.record(
            "evidence",
            operation=action,
            operator=operator,
            pid=os.getpid(),
            release=self.folder.name,
            boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            verification=getattr(self.broker, "proof", None),
            original=getattr(self.broker, "baseline", None),
            recovered_batches=ledger.recovered,
        )
        if create:
            from collections import Counter

            existing = [row[0] if isinstance(row, tuple) else row for row in facts]
            expected = [p.stop for p in self.plan.adopted if p.stop]

            def terms(rows):
                """只允许重新读取的接收时间改变，原票、数量及永久编号须逐项相同。"""
                return Counter(
                    row.model_copy(update={"at": snapshot.at}) for row in rows
                )

            if terms(existing) != terms(expected):
                raise Denied("开账基线存在未划分流水或原票条款不符")
            verified = {row.ref: row for row in existing}
            adopted = tuple(
                p.model_copy(update={"stop": verified[p.stop.ref]}) if p.stop else p
                for p in self.plan.adopted
            )
            a.claim(snapshot, adopted, commit=False)
            if opening := self.plan.initial_state():
                # 重连和换版从账本续接。已核实的在场原票仍按未消费回报逐张交付。
                a.checkpoint(owner=s.strategy, cursor=0, state=opening)
            if action == "restore":
                a.record(
                    "control",
                    reason="存储丢失后重新核验写入许可",
                    operator=operator,
                    mode="HALTED",
                    paused=True,
                    all_stopped=True,
                )
            a.store = Journal(self.r.ledger, create=True)
            ledger.close()
            a.commit()
        else:
            a.record(
                "restored",
                boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            )
            self.ingest(ns, facts, snapshot, flush=False)
            a.guard_recovery()
        bind()
        self.listener.bind(self.r.socket)
        self.listener.listen()
        self.listener.setblocking(False)
        a.before_write = self.priority
        if not self.simulated:
            self.broker.readonly = False
        a.flush()
        self.drain()
        self.launch()

    def launch(self):
        """只启动规则，未授交易权的账户仍保持停单。"""
        try:
            self.worker = Worker(self.folder, self.a)
        except (ValueError, OSError) as exc:
            self.a.record("diagnostic", reason=str(exc), stage="strategy")
            self.a.commit()
            self.failures = 3

    def ingest(self, ns, facts, snapshot=None, *, flush=True, raw=None):
        """逐笔与整户快照分别判断。快照不完整不妨碍按原约定保护。"""
        a = self.a
        a.mark(ns)
        for row in facts:
            match row:
                case fact, original, received, arrived:
                    if not 0 < received <= ns or arrived is None:
                        raise ValueError("本次查询的回报时间无效")
                    a.mark(received)
                    a.receive(fact, original, arrived_at=arrived)
                case fact, original:
                    a.receive(fact, original)
                case fact:
                    a.receive(fact)
        if a.ns != ns:
            a.mark(ns)
        if snapshot is not None:
            a.reconcile(snapshot, raw=raw)
        if flush:
            a.flush()

    def drain(self):
        """处理券商受理后可能立即到达的分笔，补挂无需等待策略。"""
        while self.broker.batch:
            self.ingest(*self.broker.batch.pop(0))

    def sample(self, row, ns):
        """每个市场输入身份只消费一次，不回补已过期机会。"""
        a = self.a
        key = row.event_id
        if (a.scope.strategy, key) in a.inputs:
            a.record("sample", key=key, reason="duplicate")
            a.commit()
            return
        if not self.worker or not self.worker.ready or self.worker.pending or a.paused:
            raise Denied("策略未准备或已暂停")
        if a.feedback[a.scope.strategy].cursor != len(
            a.feedback[a.scope.strategy].items
        ):
            raise Denied("等待逐笔消费")
        a.mark(ns)
        if self.plan.gateway and self.plan.gateway.strategy_bars:
            row = self.broker.with_minute(row)
        ctx = a.context(row)
        try:
            self.worker.dispatch(a, ctx)
        except StrategyFault as exc:
            self.retire(str(exc))
            raise Denied("策略未接收观察，保留账户托管") from exc

    def feed(self, msg):
        """隔离撮合显式输入，先核过期与实际成交，再向策略交付新市场事件。"""
        if not self.simulated:
            raise Denied("外部账户不接受注入行情")
        if self.feed_reply:
            raise Denied("上一份模拟行情仍在处理")
        frame = Frame.model_validate(msg)
        frame.check(self.a.scope, self.now)
        if msg.get("input") and (
            self.pending_sample
            or not self.worker
            or not self.worker.ready
            or self.a.paused
        ):
            raise Denied("策略没有准备接收输入")
        self.now = frame.at
        # 模拟时钟只由一帧行情推进一次。显式观察已指定这一帧的输入。
        self.frame_epoch = (
            self.a.epoch
            if self.plan.hook and not frame.input and not self.a.paused
            else None
        )
        self.a.mark()
        self.a.flush()
        self.drain()
        # 无在场委托时，询问时钟可与模拟券商发布这批行情并行。规则必须在报价核清后运行。
        if (
            self.frame_epoch is not None
            and frame.quotes
            and not self.pending_sample
            and not self.a.unsettled
            and not self.a.proposals
            and not self.a.waiting
            and self.worker
            and self.worker.ready
            and not self.worker.pending
            and not self.a.paused
        ):
            self._poll()
        ns = time.monotonic_ns()
        # 同时到达且各自独立的空单报价合为一包。存在原票或保护责任时逐条推进。
        quotes = frame.quotes
        together = (
            len(quotes) > 1
            and not self.a.unsettled
            and not self.a.waiting
            and len({q.symbol for q in quotes}) == len(quotes)
        )
        for group in [quotes] if together else ((q,) for q in quotes):
            ns, facts, snap = self.broker.read(quotes=group)
            # 只在显式模拟场景中让真实撮合后的资产先到。保留停单，并等待下一份独立快照。
            if self.plan.simulation.snapshot_first:
                self.a.mark(ns)
                self.a.reconcile(snap)
                snap = None
            self.ingest(ns, facts, snap)
            self.drain()
        if row := frame.input:
            self.pending_sample = (row, ns, self.a.epoch)
            if not self.worker.pending and (
                (flow := self.a.feedback[self.a.scope.strategy]).cursor
                == len(flow.items)
            ):
                self.pending_sample = None
                self.sample(row, ns)

    def status(self):
        """查询实时进程和可恢复的已提交状态。"""
        w = self.worker
        return dict(
            **view(self.a),
            pid=os.getpid(),
            connected=self.a.connected,
            strategy_pid=w.process.pid if w else None,
            ready=bool(w and w.ready),
            busy=bool(
                self.pending_sample
                or self.change_reply
                or self.manual_reply
                or (w and w.pending)
                or (self.frame_epoch is not None and not self.a.paused)
            ),
            failures=self.failures,
        )

    def command(self, msg):
        """本机控制与策略投递使用相互独立的通道。"""
        a = self.a
        if msg["release"] != a.release:
            raise Denied("控制目标版本已改变")
        cmd = msg["op"]
        args = msg["args"]
        if cmd == "status":
            return self.status()
        if cmd == "heartbeat":
            return dict(
                pid=os.getpid(),
                release=a.release,
                connected=a.connected,
                matched=a.trusted,
                mode=a.mode,
                revision=a.epoch,
            )
        if cmd == "control":
            a.control(**args)
        elif cmd == "revoke":
            a.revoke(**args)
        elif cmd == "feed":
            self.feed(args)
            return None if args.get("input") else self.status()
        elif cmd == "manual":
            order = OrderIntent.model_validate(args["order"])
            reason = a.propose(
                order,
                epoch=args["expected"],
                release=a.release,
                manual_owner=args["owner"],
                operator=args["operator"],
            )
            if reason:
                a.commit()
                raise Denied(reason)
        elif cmd == "liquidate":
            a.liquidate(
                [Sale.model_validate(item) for item in args["sales"]],
                expected=args["expected"],
                operator=args["operator"],
            )
        elif cmd == "cancel":
            a.cancel(
                **(args | {"expires_at": datetime.fromisoformat(args["expires_at"])})
            )
        elif cmd == "switch":
            if self.change_reply:
                raise Denied("正在核对另一份候选发布")
            if not self.switch(
                args["release_target"], args["expected"], args["operator"]
            ):
                return None
        elif cmd == "shutdown":
            if (
                a.unsettled
                or self.manual_reply
                or a.proposals
                or any(lot.role != "base" and lot.qty for lot in a.positions.values())
                or any(lot.gap_qty for lot in a.positions.values())
                or not a.paused
                or a.mode != "HALTED"
            ):
                raise Denied("先完成停单、暂停和未结责任核对")
            self.done = True
        else:
            raise Denied("不支持该控制")
        if cmd not in {"control", "revoke"}:
            a.flush()
            self.drain()
        return self.status()

    def _allow_change(self, expected, plan, release):
        """准备与替换前都按最新状态检查。保留未清仓的归属及已授权的止损。"""
        a = self.a
        a.check_scope(plan.scope, release)
        if (
            not a.paused
            or expected != a.epoch
            or a.proposals
            or any(o.initial.kind == "limit" for o in a.working())
        ):
            raise Denied("切换前须先暂停并核清普通委托")
        if not self.simulated and (
            self.plan.scope.broker != "ibkr"
            or not a.connected
            or not a.can_handover(plan.scope.symbols)
        ):
            raise Denied("外部原进程换版须核清盈透原仓、条款和在途并保持停单")
        if not self.simulated:
            _check_custody(a, plan, self.r, previous=self.plan)

    @staticmethod
    def _checked(folder):
        """只把验证发布时的文件错误作为换版拒绝，账户存储和网关故障仍须上报。"""
        try:
            return verify(folder, folder.name)
        except OSError as error:
            raise Denied(f"换版发布不可读 {folder.name} {error}") from error

    def switch(self, release, expected, operator):
        """同一账户与网关切换策略。外部合约核实与成交、人工控制并行。"""
        import re

        if (
            not operator
            or not re.fullmatch("[a-f0-9]{64}", release)
            or release == self.a.release
        ):
            raise Denied("需要明确的操作者与新发布摘要")
        folder = self.r.root / "releases" / release
        plan, meta = self._checked(folder)
        _, current = self._checked(self.folder)
        self._allow_change(expected, plan, release)
        if (
            meta["resources"] != current["resources"]
            or plan.simulation != self.plan.simulation
            or plan.scope.broker != self.plan.scope.broker
            or meta["environment"] != current["environment"]
            or {k: v for k, v in meta["files"].items() if k.startswith("platform/")}
            != {k: v for k, v in current["files"].items() if k.startswith("platform/")}
            or any(
                lot.qty and lot.stop and lot.symbol not in plan.scope.symbols
                for lot in self.a.positions.values()
            )
        ):
            raise Denied("账户、撮合、保护范围或平台代码不兼容")
        if not self.simulated:
            self.broker.begin_change(plan, self.clock())
            return False
        self._install(folder, plan, operator)
        return True

    def _install(self, folder, plan, operator, verified=None):
        """新发布保持停单和暂停。策略载入失败时由原账户继续履责。"""
        a = self.a
        release = folder.name
        if self.worker:
            self.worker.close(discard=True)
            self.worker = None
        self.pending_sample = None
        self.frame_epoch = None
        self.poll_after = None if self.simulated else 0
        a.prepare(plan.scope, release)
        self.folder, self.plan = folder, plan
        a.record(
            "evidence",
            operation="switch",
            operator=operator,
            release=release,
            pid=os.getpid(),
            contracts=verified,
        )
        a.commit()
        self.failures = 0
        self.now = max(self.now, plan.scope.start)
        a.mark()
        self.launch()

    def advance_change(self):
        """合约验证不阻塞账户循环。新限制、断开的控制端或迟到回调均不能激活候选。"""
        conn, args = self.change_reply
        try:
            if args["expected"] != self.a.epoch or select.select([conn], [], [], 0)[0]:
                raise Denied("换版期间限制或控制连接已改变")
            if not self.broker.change_ready():
                return
            folder = self.r.root / "releases" / args["release_target"]
            plan, _ = self._checked(folder)
            self.priority()
            self._allow_change(args["expected"], plan, folder.name)
            confirmed = self.broker.apply_change(plan, self.clock())
        except (Denied, ValueError, KeyError, TypeError) as error:
            self.broker.abandon_change()
            self.change_reply = None
            self.a.record(
                "diagnostic",
                stage="switch",
                release=args["release_target"],
                reason=str(error),
            )
            self.a.commit()
            self._reply(conn, dict(ok=False, reason=str(error)))
            return
        self.change_reply = None
        self._install(folder, plan, args["operator"], confirmed)
        self._reply(conn, dict(ok=True, result=self.status()))

    def finish_manual(self, error=None):
        """人工回读期间继续处理撤权和原单。回读完成后用原指令重新检查权限。"""
        conn, msg = self.manual_reply
        self.manual_reply = None
        if error:
            self._reply(conn, {"ok": False, "reason": error})
        else:
            self.a.mark()
            self._respond(conn, msg, prepared=True)

    def _respond(self, conn, msg, *, prepared=False):
        """对无效请求明确拒绝，断开的控制端不能中止账户。"""
        try:
            if (
                not prepared
                and msg["op"] in {"manual", "liquidate"}
                and (prepare := getattr(self.broker, "prepare_manual", None))
            ):
                if self.manual_reply or msg["release"] != self.a.release:
                    raise Denied("人工回读尚未完成或目标发布已改变")
                prepare(self.a, msg["args"]["expected"])
                self.manual_reply = (conn, msg)
                return
            result = self.command(msg)
        except (Denied, ValueError, KeyError, TypeError) as exc:
            self._reply(conn, {"ok": False, "reason": str(exc)})
            return
        if result is None and msg["op"] == "switch":
            self.change_reply = (conn, msg["args"])
            return
        if result is None:
            self.feed_reply = (
                conn,
                self.a.scope.strategy,
                msg["args"]["input"]["event_id"],
                self.a.epoch,
            )
            return
        self._reply(conn, {"ok": True, "result": result})

    def _reply(self, conn, data):
        """已确认的输入无需靠调用者高频查询判断是否消费。"""
        with conn:
            try:
                send(conn, data)
            except (BrokenPipeError, ConnectionResetError, BlockingIOError):
                self.a.record("diagnostic", reason="control_reply_disconnected")
                self.a.commit()

    def priority(self):
        """最后调用券商写入前先受理已经到达的停单和撤权。"""
        while True:
            try:
                conn, _ = self.listener.accept()
            except BlockingIOError:
                break
            _, uid, _ = struct.unpack(
                "3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != os.getuid() or len(self.clients) >= 32:
                conn.close()
                continue
            conn.setblocking(False)
            self.clients.append(conn)
        for conn in self.clients.copy():
            try:
                msg = receive(conn)
            except BlockingIOError:
                continue
            except (EOFError, ValueError, ConnectionResetError):
                conn.close()
                self.clients.remove(conn)
                continue
            self.clients.remove(conn)
            if (
                not isinstance(msg, dict)
                or set(msg) != {"args", "op", "release"}
                or not isinstance(msg["op"], str)
                or not isinstance(msg["args"], dict)
            ):
                conn.close()
            elif msg["op"] in {"control", "revoke"}:
                self._respond(conn, msg)
            else:
                self.defer.append((conn, msg))

    def retire(self, reason):
        """异常不确认消费。限次重新载入最后一次完整检查点。"""
        w = self.worker
        self.worker = None
        self.failures += 1
        self.retry_after = time.monotonic() + self.failures
        self.a.record("diagnostic", stage="strategy", reason=reason, pid=w.process.pid)
        self.a.commit()
        w.close(discard=True)

    def _poll(self):
        """同一轮只询问一次插件。消费完先前成交后才能请求新的决策时点。"""
        flow = self.a.feedback[self.a.scope.strategy]
        if flow.cursor != len(flow.items):
            return
        if self.simulated:
            epoch, self.frame_epoch = self.frame_epoch, None
            if epoch != self.a.epoch:
                self.a.record(
                    "sample", clock_at=self.now, epoch=epoch, reason="epoch_changed"
                )
                self.a.commit()
                return
        else:
            self.poll_after = time.monotonic() + 0.2
        try:
            self.worker.dispatch(self.a, "poll")
        except StrategyFault as exc:
            self.retire(str(exc))

    def strategy_step(self):
        """保护和人工命令优先。策略错误或阻塞不占用账户事件循环。"""
        w = self.worker
        a = self.a
        if w is None:
            if self.failures < 3 and time.monotonic() >= self.retry_after:
                self.launch()
            return
        if select.select([w.sock], [], [], 0)[0]:
            row = w.accept(a)
            if row:
                self.pending_sample = (row, time.monotonic_ns(), a.epoch)
        if self.broker.batch:
            self.drain()
        if w.pending or not w.ready:
            if time.monotonic_ns() - w.sent_at > 40_000_000_000:
                self.retire("timeout")
            return
        if a.paused:
            self.pending_sample = None
            self.frame_epoch = None
            return
        a.mark()
        if w.dispatch(a):
            return
        if self.pending_sample:
            row, ns, epoch = self.pending_sample
            self.pending_sample = None
            if epoch != a.epoch:
                a.record("sample", key=row.event_id, reason="epoch_changed")
                a.commit()
                return
            if not self.simulated:
                if (a.scope.strategy, row.event_id) in a.inputs:
                    a.record("sample", key=row.event_id, reason="duplicate")
                    a.commit()
                    return
                received = self.broker.sample(self, row, ns)
                if received is None:
                    self.pending_sample = (row, ns, epoch)
                    return
                ns = received
            try:
                self.sample(row, ns)
            except Denied as exc:
                a.record("sample", key=row.event_id, reason=str(exc))
                a.commit()
        elif self.plan.hook and (
            self.frame_epoch is not None
            or self.poll_after is not None
            and time.monotonic() >= self.poll_after
        ):
            self._poll()

    def loop(self):
        """持续收取回报，普通策略单到期独立处理。"""

        def stop(*args):
            """外部终止要求持久化结束原因，禁止继续新风险。"""
            self.stopping = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        a = self.a
        while not self.done and not self.stopping:
            fds = [self.listener, *self.clients]
            if self.worker:
                fds.append(self.worker.sock)
            if not self.simulated:
                fds.extend(self.broker.inputs())
            readable = select.select(fds, [], [], 0.025)[0]
            # 单独的策略回包可直接处理，外发仍重读控制口。未决保护始终优先。
            if not (
                self.worker
                and self.worker.pending
                and readable == [self.worker.sock]
                and not a.proposals
                and (self.simulated and not a.staged or self._market_only())
            ):
                a.mark()
                self.priority()
                while self.defer:
                    self._respond(*self.defer.pop(0))
                if self.done:
                    break
                if not self.simulated:
                    self.broker.pump(self)
                a.mark()
                if not (self.pending_sample and self._market_only()):
                    a.flush()
                self.drain()
                if self.change_reply:
                    self.advance_change()
            try:
                self.strategy_step()
            except StrategyFault as exc:
                self.retire(str(exc))
            if self.feed_reply:
                conn, owner, key, epoch = self.feed_reply
                if (owner, key) in a.inputs:
                    self._reply(conn, {"ok": True, "result": self.status()})
                    self.feed_reply = None
                elif (
                    self.worker is None
                    or epoch != a.epoch
                    or not (self.pending_sample or self.worker.pending)
                ):
                    self._reply(
                        conn, {"ok": False, "reason": "输入尚未确认消费，须查询回执"}
                    )
                    self.feed_reply = None
        a.record(
            "evidence",
            operation="exit",
            pid=os.getpid(),
            unsettled=sorted(a.unsettled),
            **(dict(traffic=self.broker.traffic()) if self.plan.gateway else {}),
        )
        a.commit()

    def _market_only(self):
        """无原票责任时可把成功快照和当次行情连同策略检查点一次落账。"""
        a = self.a
        return (
            bool(a.staged)
            and a.trusted
            and not (a.unsettled or a.proposals or a.waiting or a.scheduled)
            and all(kind in {"sample", "snapshot"} for kind, _ in a.staged)
        )

    def close(self):
        """先关闭券商连接，再释放账户发送权。"""
        if self.manual_reply:
            self.manual_reply[0].close()
        if self.change_reply:
            self.change_reply[0].close()
        if self.worker:
            self.worker.close()
        if self.child:
            close_child(self.child, self.broker.sock)
        elif self.broker:
            self.broker.close()
        if self.a:
            self.a.store.close()
        self.listener.close()


def run(folder, digest, sandbox, external, action, previous, operator, seconds=None):
    """仅运行校验通过的冻结代码和明确绑定的账户路径。"""
    if Path(__file__).resolve().parents[2] != folder / "platform":
        raise PermissionError("执行模块来自发布外")
    plan, meta = verify(folder, digest)
    r = resolve(plan, sandbox, external)
    if r.evidence() != meta["resources"] or folder != r.root / "releases" / digest:
        raise PermissionError("冻结路径与实际账户资源不一致")
    if (
        plan.gateway
        and plan.gateway.market_only
        and action not in {"watch", "validate"}
    ):
        raise Denied("行情专用发布不允许接管、交易或获取账户数据")
    # 准备结论仅针对当前读数。恢复中先核清原仓，拥塞不得阻断旧账户核账。
    market = {}
    if plan.gateway and action in {"validate", "check", "claim", "watch"}:
        market = availability(r, plan.gateway)
        if (action in {"watch", "claim"} or seconds is not None) and market[
            "conflicts"
        ]:
            raise Denied(f"客户号或行情配额冲突 {market}")
    if action == "watch":
        if not plan.gateway:
            raise Denied("只读行情观察要求明确指定盈透网关")
        broker = external_broker(plan, r)
        try:
            for row in broker.watch(seconds):
                print(as_bytes(dict(release=digest, **row)).decode(), flush=True)
        finally:
            broker.close()
        return
    if action in {"check", "validate"} or (action == "claim" and plan.gateway):
        # 首次接管前验证实际规则的需求。恢复中的账户优先核清原单和保护。
        state, basis = _validation_state(plan, r)
        process, sock = run_child(folder, "strategy", state=state)
        try:
            loaded = receive(sock)
            if loaded["pid"] != process.pid or loaded["release"] != digest:
                raise PermissionError("核验载入版本不符")
            proof = {k: loaded[k] for k in ("pid", "rule", "clock", "coverage")}
        finally:
            close_child(process, sock)
        if action == "validate":
            print(
                as_bytes(
                    dict(
                        release=digest,
                        loaded=proof,
                        basis=basis,
                        offline=True,
                        market=market,
                    )
                ).decode(),
                flush=True,
            )
        if proof["coverage"] and "error" in proof["coverage"]:
            raise Denied(proof["coverage"]["error"])
        if action == "validate":
            if market.get("conflicts"):
                raise Denied(f"客户号或行情配额冲突 {market}")
            return
    if action == "check":
        if seconds is not None and not plan.gateway:
            raise Denied("连续核验只支持已登记的盈透模拟账户")
        broker = external_broker(plan, r)
        try:
            if seconds is not None:
                for row in broker.watch(seconds, valuation=True):
                    if row["kind"] == "start":
                        row.update(loaded=proof, basis=basis, market=market)
                    print(as_bytes(dict(release=digest, **row)).decode(), flush=True)
                return
            print(
                as_bytes(
                    dict(
                        release=digest,
                        host=os.getpid(),
                        loaded=proof,
                        basis=basis,
                        market=market,
                        **broker.verify(),
                    )
                ).decode(),
                flush=True,
            )
        finally:
            broker.close()
        return
    if action not in {"claim", "restore", "resume", "upgrade"}:
        raise Denied("未知账户启动动作")
    with sender(
        r, action=action, previous=previous, paper=bool(plan.simulation)
    ) as bind:
        service = Service(folder, plan, r)
        try:
            service.start(action, bind, operator)
            print(
                json.dumps(dict(pid=os.getpid(), release=digest, source=__file__)),
                flush=True,
            )
            service.loop()
        finally:
            service.close()
