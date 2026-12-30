"""把已冻结原生程序的目标文件转成受账户控制的单笔市价委托。"""

import hashlib
import json
from datetime import UTC, timedelta
from decimal import Decimal

from qrs.brokers.accounts.portfolio import account_portfolio
from qrs.brokers.orders.intent import OrderIntent
from qrs.strategy.definition.core import StrategyContext, core_state, restore_core


class TerminalSignals:
    """为原生目标文件保存消费水位和唯一待执行指令，成交由终端与账户账本核对。"""

    def __init__(self, core, session, store, binding):
        """每次启动建立新收件目录。上次未决目标必须先独立核查。"""
        self.core, self.session, self.store = core, session, store
        self.binding = binding
        proof = store.latest_payload("terminal_checkpoint") or {}
        if proof.get("pending"):
            raise PermissionError("原生目标跨启动仍有待执行指令，须核实原件")
        restore_core(core, proof.get("state", {}))
        self.pending = None
        broker = session.broker
        manifest = session.manifest
        if (
            "market" not in broker.capabilities().order_types
            or len(manifest.symbols) != 1
            or manifest.account_digest != binding.account_digest
            or manifest.native_model_sha256 != binding.sha256
        ):
            raise ValueError("原生目标桥接需要冻结的单品种市价授权")
        self.identity = dict(
            build_id=binding.build_id,
            run_id=binding.run_id,
            parameters=binding.parameters,
            login=broker.login,
            server=broker.expected_server,
            environment=broker.environment,
            magic=broker.magic,
            symbol=manifest.symbols[0],
            interval="1h",
        )
        self.started = session.clock.now()
        binding.inbox_directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        store.append(
            "terminal_start",
            dict(
                **self.identity,
                sha256=binding.sha256,
                started_at=self.started.isoformat(),
                release_id=manifest.release_id,
                account_digest=manifest.account_digest,
            ),
        )
        self.last = store.latest_payload("terminal_receipt")

    def accept(self, decision):
        """独立回读原生文件，逐项匹配，不接受读取器补填的构建、目标或启动证据。"""
        at = decision.signal_at.astimezone(UTC)
        stamp = int(at.timestamp())
        path = self.binding.inbox_directory / f"{stamp}.json"
        if (
            path.is_symlink()
            or not path.is_file()
            or not 0 < path.stat().st_size <= 65536
        ):
            raise ValueError("缺少独立原生信号文件")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        row = json.loads(raw)
        if (
            not isinstance(row, dict)
            or set(row) != set(self.identity) | {"closed", "bars", "target"}
            or any(
                json.dumps(row[k], sort_keys=True) != json.dumps(v, sort_keys=True)
                for k, v in self.identity.items()
            )
            or decision.model_digests != (self.binding.sha256,)
            or decision.input_version != digest
            or decision.features != row
            or row["closed"] != stamp
            or at != at.replace(minute=0, second=0, microsecond=0)
            or type(row["target"]) is not int
            or row["target"] < 0
            or not isinstance(row["bars"], list)
            or not row["bars"]
        ):
            raise ValueError("原生信号与生产者、冻结参数、账户或本次启动不符")
        for i, bar in enumerate(reversed(row["bars"])):
            if (
                not isinstance(bar, list)
                or len(bar) != 2
                or bar[0] != stamp - 3600 * i
                or not isinstance(bar[1], str)
                or not Decimal(bar[1]).is_finite()
                or Decimal(bar[1]) <= 0
            ):
                raise ValueError("原生输入缺失已收盘小时柱")
        if self.last and stamp <= self.last["closed"]:
            if self.last["raw_sha256"] == digest:
                return False
            raise ValueError("原生目标小时冲突或倒序")
        if (
            not max(self.started, at)
            <= decision.available_at
            <= self.session.clock.now()
            < at + timedelta(minutes=2)
        ):
            raise ValueError("原生目标过期或尚不可知")
        self.last = dict(
            closed=stamp,
            raw_sha256=digest,
            raw=raw.decode(),
            received=decision.available_at.isoformat(),
        )
        self.store.append("terminal_receipt", self.last, "terminal:" + str(stamp))
        return True

    def process(self, event):
        """已知信号只生成一次委托，在有效窗口内经唯一发送者提交。"""
        broker, clock = self.session.broker, self.session.clock
        if event.decision and self.accept(event.decision):
            decision = event.decision
            if self.pending or broker.open_orders():
                raise ValueError("上次原生目标仍有在途委托")
            quotes = {s: broker.latest_quote(s) for s in self.session.manifest.symbols}
            context = StrategyContext(
                decision_at=clock.now(),
                available_at=decision.available_at,
                input_version=decision.input_version,
                portfolio=account_portfolio(self.session),
                quotes=quotes,
                features=decision.features,
                model_digests=decision.model_digests,
            )
            actions = [OrderIntent.model_validate(i) for i in self.core.on_bar(context)]
            if len(actions) > 1 or any(
                i.action != "submit"
                or i.after_client_order_ids
                or i.order_type != "market"
                or i.symbol not in quotes
                or i.effective_at <= context.decision_at
                or i.expires_at > decision.signal_at + timedelta(minutes=2)
                for i in actions
            ):
                raise ValueError("原生目标只支持下一时刻的单笔市价调整")
            self.pending = next(iter(actions), None)
            if self.pending:
                self.validate_target(self.pending, decision.features["target"])
        now = clock.now()
        if self.pending and now >= self.pending.effective_at:
            intent = self.pending
            if now < intent.expires_at:
                self.validate_target(intent, json.loads(self.last["raw"])["target"])
                result = self.session.submit_order(intent.to_broker_request(now))
                self.store.append(
                    "terminal_order",
                    result.model_dump(mode="json"),
                    "ticket:" + intent.client_order_id,
                )
            else:
                self.store.append("terminal_expiry", intent.model_dump(mode="json"))
            self.pending = None
        self.store.append(
            "terminal_checkpoint",
            {
                "state": core_state(self.core),
                "pending": self.pending.model_dump(mode="json")
                if self.pending
                else None,
            },
        )

    def validate_target(self, intent, units):
        """从原件独立核对标的单位、可控实仓与订单方向。持仓变化时禁止沿用旧指令。"""
        broker = self.session.broker
        spec = broker.symbol_spec(intent.symbol)
        positions, orders = broker.managed_inventory()
        held = positions[0].quantity if positions else Decimal(0)
        delta = spec.native_quantity(Decimal(units)) - held
        if (
            orders
            or not delta
            or abs(delta) != intent.quantity
            or (intent.side == "buy") != (delta > 0)
            or intent.reduce_only != (delta < 0)
            or (delta < 0 and intent.position_id != positions[0].position_id)
            or (delta > 0 and (positions or intent.position_id))
        ):
            raise ValueError("原生目标与持仓、数量或可控原票不符")

    def close(self):
        """终端连接由账户会话统一释放。"""
