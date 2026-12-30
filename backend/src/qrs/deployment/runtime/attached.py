"""已登记的模拟发布通过私有连接使用账户进程。原生引擎在策略进程，原单、账户连接和发送权留在账户端。"""

import json
import socket
import threading
from datetime import datetime
from pathlib import Path

from qrs.brokers import contracts as facts
from qrs.brokers.accounts.control import endpoint, peer
from qrs.data.instruments.clock import SystemClock
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.releases.releases import verify_release
from qrs.io import read_json
from qrs.storage.event_journal import EventJournal

from .account_link import StrategyLink


def require_account_input(manifest, *, continuous):
    """本机模拟接受显式输入。外部模拟只接受限时授权的冻结行情入口。"""
    policy = manifest.execution_policy
    if manifest.broker.kind == "alpaca" and manifest.risk_limits.allow_equity_short:
        raise PermissionError("Alpaca 账户接入只允许核验净多头的模拟发布")
    local = manifest.broker.kind == "paper_sim"
    external = manifest.broker.kind in {"ibkr", "alpaca", "mt5"}
    if (
        manifest.environment != "paper"
        or not manifest.strategy_id
        or manifest.native_model_sha256
        or manifest.fixed_replay_run_id
        or manifest.observation_only
        or not policy.allow_order_submission
        or policy.session_scoped
        or not manifest.symbols
        or not (
            local
            and not continuous
            and not manifest.deployment_hook
            or external
            and continuous
            and manifest.deployment_hook
            and policy.require_human_arm
            and policy.authorization_expires_at
        )
    ):
        raise PermissionError(
            "账户接入需要本机模拟显式输入，或已冻结并限时授权的外部模拟连续输入"
        )


def attach(control, header):
    """仅接受已登记的冻结包。外部报价由唯一持有者提供。"""
    if set(header) != {"action", "directory", "sha256"}:
        raise PermissionError("策略接入参数无效")
    directory = Path(header["directory"]).resolve(strict=True)
    code = header["sha256"]
    verified = verify_release(directory, code)
    manifest = load_deployment_manifest(directory / "deployment.yaml")
    owner = control.account
    registry = Deployments(owner.settings)
    dep, release = manifest.deployment_id, manifest.release_id
    base = registry.directory(dep)
    registered = read_json(base / "releases" / (release + ".json"))
    if verified.get("sender_protocol") != 2 or (
        registered["deployment_id"],
        registered["release_id"],
        registered["sha256"],
    ) != (dep, release, code):
        raise PermissionError("账户接入需要已登记的模拟策略发布")
    require_account_input(manifest, continuous=bool(manifest.deployment_hook))
    expires = manifest.execution_policy.authorization_expires_at
    if expires and not owner.clock.now() < expires <= owner.manifest.expires_at:
        raise PermissionError("策略期限超出账户授权")
    identity = JournalIdentity(
        deployment_id=dep,
        release_id=release,
        strategy_id=manifest.strategy_id,
        created_at=registry.get(dep).baseline_at,
    )
    with control.mutex:
        if (
            getattr(control, "closing", False)
            or getattr(control, "link", None) is not None
            or control.state()["halted"]
        ):
            raise PermissionError("策略通道已占用或账户停单")
        folder = base / "journals" / release
        if any(p.parent != folder for p in folder.parent.glob("*/events.sqlite3")):
            raise PermissionError("原日志需要正式移交")
        owner.require_known_outcomes()
        journal = EventJournal(identity, folder)
        link = StrategyLink(control, manifest, journal)

        def verify_checkpoint(name, switching):
            """同版重连只能从已完成的输入与核准的检查点继续，不接管未核实的旧版。"""
            if switching or name != release:
                raise PermissionError("不接受跨版本自动接管")
            shutdown = journal.latest_payload("vnpy_shutdown") or {}
            if shutdown.get("state") in ("pending", "running"):
                raise PermissionError("停机尚未完成")
            for item in journal.iter_kind_events({"deployment_input"}):
                if not journal.event("complete:" + item.payload["event_id"]):
                    raise PermissionError("运行中断，需核对原决策")
            for item in journal.iter_kind_events({"vnpy_submission"}):
                client = item.payload["client_id"]
                status = owner.recorded_submission(client)
                if status is None or item.payload[
                    "request"
                ] != status.request.model_dump(mode="json"):
                    raise PermissionError("原单与已记录策略请求不符")
                link.members.add(client)
            _verify_working(link, journal.latest_payload("vnpy_checkpoint") or {})

        link.activate(recover=verify_checkpoint)
        return link


def _verify_working(link, checkpoint):
    """按原始引用、同票修改链、独立回读和整户净量验证仍在生效的保护。"""
    expected = {}
    if checkpoint and checkpoint["release"] != link.session.manifest.release_id:
        raise PermissionError("检查点发布与账户不符")
    for ticket, raw in checkpoint.get("tickets", {}).items():
        prior = facts.BrokerOrderStatus.model_validate(raw)
        if prior.request.persistent_protection and prior.state in {
            "open",
            "partially_filled",
        }:
            expected[ticket] = prior
    for ticket, (root, verified) in link.account.verified_protection(
        allow_manual=True
    ).items():
        prior = expected.pop(ticket, None)
        if (
            root not in link.members
            or verified.request.client_order_id not in link.members
            or not prior
            or prior.request != verified.request
            or prior.order_id != ticket
            or prior.filled_quantity != verified.filled_quantity
        ):
            raise PermissionError("仍有未核实的活动委托或保护变化")
    if expected:
        raise PermissionError("原保护已经变化，须核对成交和持仓")


def query(link, row):
    """读取已验证会话中的指定事实。严禁将客户端方法名转发到任意账户接口。"""
    action = row["action"]
    broker = link.account.broker
    with link.control.mutex:
        if action == "generation":
            return link.control.state()
        if action == "reconcile":
            link.session.observe()
            return True
        if action == "outcomes":
            link.session.require_known_outcomes()
            return True
        if action == "capabilities":
            return broker.capabilities().model_dump(mode="json")
        if action == "portfolio":
            snapshot, positions, orders = link.account.inventory()
            return dict(
                account=snapshot.model_dump(mode="json"),
                positions=[p.model_dump(mode="json") for p in positions],
                orders=[o.model_dump(mode="json") for o in orders],
            )
        if action == "equity":
            return broker.account_snapshot().model_dump(mode="json")
        if action == "positions":
            return [p.model_dump(mode="json") for p in broker.positions()]
        if action == "orders":
            return [o.model_dump(mode="json") for o in broker.open_orders()]
        if action == "statements":
            entries = broker.fetch_statement_entries(
                datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])
            )
            link.session.record_statements(entries)
            return [e.model_dump(mode="json") for e in entries]
        if action in {"spec", "quote", "simulation"}:
            symbol = row["symbol"]
            if symbol not in link.session.manifest.symbols:
                raise PermissionError("标的越界")
            if action == "simulation":
                quote = facts.BrokerQuote.model_validate(row["quote"])
                if (
                    broker.adapter_id != "paper_sim"
                    or quote.symbol != symbol
                    or quote.observed_at > link.account.clock.now()
                ):
                    raise PermissionError("只允许本地模拟输入")
                broker.process_quote(quote)
                return True
            value = (
                broker.symbol_spec(symbol)
                if action == "spec"
                else broker.latest_quote(symbol)
            )
            if (
                action == "quote"
                and broker.adapter_id != "paper_sim"
                and (
                    value.symbol != symbol
                    or not 0
                    <= (link.account.clock.now() - value.observed_at).total_seconds()
                    <= link.account.limits.max_quote_age_seconds
                )
            ):
                raise ValueError("stale_quote")
            return value.model_dump(mode="json")
        if action in {"status", "cancel", "recorded", "phase"}:
            client = row["client"]
            if (
                action == "phase"
                and client
                and (client == link.last_attempt or client in link.members)
            ):
                return link.session.submission_phase(client)
            if client not in link.members:
                raise PermissionError("缺少本代自动订单归属")
            prior = link.session.recorded_submission(client)
            if prior is None:
                raise ValueError("自动订单尚未核实")
            if action == "recorded":
                return prior.model_dump(mode="json")
            if row["ticket"] != prior.order_id:
                raise ValueError("原票不匹配")
            if action == "cancel":
                if prior.request.persistent_protection:
                    link.require_protected_exit(prior, row.get("token"))
                link.session.cancel_order(prior.order_id, request=prior.request)
            return link.session.order_status(prior.order_id, prior.request).model_dump(
                mode="json"
            )
        raise PermissionError("未开放的策略通道动作")


class AttachedSession:
    """冻结进程只持有策略专用通道。读写均使用账户端的唯一券商会话。"""

    def __init__(self, settings, manifest, directory, sha256):
        """只记录已验证的发布参数，连接在正式启动时建立。"""
        self.uses_account_service = True
        self.settings, self.manifest = settings, manifest
        self.registry = Deployments(settings)
        self.clock = SystemClock()
        self.limits = manifest.risk_limits
        self.header = dict(directory=str(directory), sha256=sha256)
        self.mutex = threading.Lock()
        self.broker = AccountFacts(self)
        self.kill_switch = self
        self.armed = False
        self.channel = None
        self.token = None

    def ask(self, action, **fields):
        """仅串行传输完整 JSON。断线不重发。"""
        with self.mutex:
            self.channel.sendall(
                json.dumps(dict(action=action, **fields)).encode() + b"\n"
            )
            raw = self.reader.readline(8 << 20)
            if not raw.endswith(b"\n"):
                raise ConnectionError("账户端未确认，须核对原票")
            result = json.loads(raw)
            if not result["ok"]:
                raise PermissionError(result["error"])
            return result["result"]

    def connect(self):
        """核验本机身份后永久切换为策略协议。"""
        self.channel = socket.socket(socket.AF_UNIX)
        self.channel.settimeout(15)
        self.channel.connect(
            endpoint(self.manifest.environment + "-" + self.manifest.account_digest)
        )
        peer(self.channel)
        self.reader = self.channel.makefile("rb")
        self.ask("attach", **self.header)

    def arm(self, *, confirm, switch_from, recover, shutdown_pending):
        """发送锁已在账户端，策略端必须另行核验原生检查点。"""
        release = self.manifest.release_id
        if not confirm or switch_from or shutdown_pending(release):
            raise PermissionError("策略尚不能接入账户")
        recover(release, False)
        self.armed = True

    def disconnect(self):
        """只退出本代，等待账户端核实撤控。"""
        self.armed = False
        if self.channel:
            if hasattr(self, "reader"):
                self.reader.close()
            self.channel.close()

    def status(self):
        """供持续循环判断账户限制。普通策略暂停不写账户停单。"""
        from types import SimpleNamespace

        state = self.ask("generation")
        return SimpleNamespace(
            state="halted" if state["halted"] else "armed", paused=state["paused"]
        )

    def halt(self, reason):
        """单独撤销本策略，整户权限留给账户控制入口。"""
        self.armed = False
        self.token = None

    def begin_input(self):
        """在生成决策之前绑定干预代。不把旧信号重新授权。"""
        reply = self.ask("snapshot")
        self.token = reply["token"]
        return reply["reason"] if self.token is None else None

    def submit_order(self, request, *, allow_halted_reduction=False):
        """只引用刚落账的策略决策，新的账户干预立即使余下意图失效。"""
        if not self.armed or not self.token:
            raise PermissionError("本次决策没有发送权")
        response = self.ask(
            "intent", token=self.token, request=request.model_dump(mode="json")
        )
        self.token = response["token"]
        return facts.BrokerOrderStatus.model_validate(response["order"])

    def order_status(self, ticket, request):
        """只核对本策略原单。"""
        return self.broker.order_status(ticket, request)

    def cancel_order(self, ticket, *, request=None):
        """撤单必须带原始客户身份。"""
        if request is None:
            raise PermissionError("撤单缺少原始客户身份")
        return self.ask(
            "cancel", ticket=ticket, client=request.client_order_id, token=self.token
        )

    def submission_phase(self, client):
        """核查自动指令持久阶段。"""
        return self.ask("phase", client=client)

    def recorded_submission(self, client):
        """重连后从账户恢复已有提交。"""
        return facts.BrokerOrderStatus.model_validate(
            self.ask("recorded", client=client)
        )

    def require_known_outcomes(self):
        """未知动作不能签收。"""
        self.ask("outcomes")

    def observe(self):
        """账户侧落账，网页另读。"""
        self.ask("reconcile")

    def idle_decision_batch(self, since):
        """本地引擎不提供跨调用缓存。"""
        return None

    def record_statements(self, entries):
        """账户端交付时已经持久化，逐条核查本地类型。"""
        if any(not isinstance(e, facts.BrokerStatementEntry) for e in entries):
            raise ValueError("流水响应类型异常")


class AccountFacts:
    """原生组合所需的只读券商事实与本地模拟行情。"""

    def __init__(self, session):
        """沿用策略专用通道。"""
        self.session = session
        self.adapter_id = session.manifest.broker.kind

    def portfolio_snapshot(self):
        """账户端核验身份后一次返回资金、持仓和在途占用。"""
        row = self.session.ask("portfolio")
        return (
            facts.BrokerAccountSnapshot.model_validate(row["account"]),
            [facts.BrokerPosition.model_validate(p) for p in row["positions"]],
            [facts.BrokerOrderStatus.model_validate(o) for o in row["orders"]],
        )

    def capabilities(self):
        """按实际券商能力装配。"""
        return facts.BrokerCapabilities.model_validate(self.session.ask("capabilities"))

    def symbol_spec(self, symbol):
        """返回合约原件。"""
        return facts.BrokerSymbolSpec.model_validate(
            self.session.ask("spec", symbol=symbol)
        )

    def latest_quote(self, symbol):
        """读取同一模拟引擎定价。"""
        return facts.BrokerQuote.model_validate(
            self.session.ask("quote", symbol=symbol)
        )

    def process_quote(self, quote):
        """仅通过账户进程推进本机模拟引擎。"""
        self.session.ask(
            "simulation", symbol=quote.symbol, quote=quote.model_dump(mode="json")
        )

    def account_snapshot(self):
        """返回账户净值、现金与余额。"""
        return facts.BrokerAccountSnapshot.model_validate(self.session.ask("equity"))

    def positions(self):
        """包括人工持仓。"""
        return [
            facts.BrokerPosition.model_validate(v)
            for v in self.session.ask("positions")
        ]

    def open_orders(self):
        """保留全部活动占用。"""
        return [
            facts.BrokerOrderStatus.model_validate(v)
            for v in self.session.ask("orders")
        ]

    def fetch_statement_entries(self, start, end):
        """已由账户端签收入账的真实流水。"""
        return [
            facts.BrokerStatementEntry.model_validate(v)
            for v in self.session.ask(
                "statements", start=start.isoformat(), end=end.isoformat()
            )
        ]

    def order_status(self, ticket, request):
        """只查可证明关联的原单。"""
        status = facts.BrokerOrderStatus.model_validate(
            self.session.ask("status", ticket=ticket, client=request.client_order_id)
        )
        if status.request != request or status.order_id != ticket:
            raise ValueError("策略原票已变化")
        return status
