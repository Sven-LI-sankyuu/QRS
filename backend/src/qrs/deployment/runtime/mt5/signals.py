"""把已冻结原生程序的目标文件转成受账户控制的单笔市价委托。"""

from qrs.brokers.accounts.portfolio import account_portfolio
from qrs.brokers.orders.intent import OrderIntent
from qrs.strategy.definition.core import StrategyContext, core_state, restore_core


class TerminalSignals:
    """为原生目标文件保存消费水位和唯一待执行指令，成交由终端与账户账本核对。"""

    def __init__(self, core, session, store):
        """只恢复本发布的原生信号检查点，原账户的未知订单仍适用。"""
        self.core, self.session, self.store = core, session, store
        proof = store.latest_payload("terminal_checkpoint") or {}
        restore_core(core, proof.get("state", {}))
        self.pending = (
            OrderIntent.model_validate(proof["pending"])
            if proof.get("pending")
            else None
        )
        if "market" not in session.broker.capabilities().order_types:
            raise ValueError("原生目标桥接需要市价委托")

    def process(self, event):
        """已知信号只生成一次委托，在有效窗口内经唯一发送者提交。"""
        broker, clock = self.session.broker, self.session.clock
        if event.decision:
            decision = event.decision
            if self.pending or broker.open_orders():
                raise ValueError("上次原生目标仍有在途委托")
            if tuple(decision.model_digests) != (
                self.session.manifest.native_model_sha256,
            ):
                raise ValueError("原生信号程序摘要与冻结发布不符")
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
                for i in actions
            ):
                raise ValueError("原生目标只支持下一时刻的单笔市价调整")
            self.pending = next(iter(actions), None)
        now = clock.now()
        if self.pending and now >= self.pending.effective_at:
            intent = self.pending
            if now < intent.expires_at:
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

    def close(self):
        """终端连接由账户会话统一释放。"""
