"""保存原生引擎无法表达的有效期、动作依赖和同票修改历史。"""

from qrs.brokers.contracts import BrokerOrderStatus
from qrs.brokers.orders.intent import OrderIntent


class WorkingInstructions:
    """以券商票号确定当前条款，以稳定客户身份保留全部历史动作。"""

    def __init__(self, saved):
        """恢复原始指令、已消费动作与票号映射，券商终态由调用方查询。"""
        self.intents = {
            k: OrderIntent.model_validate(v)
            for k, v in saved.get("intents", {}).items()
        }
        self.done = dict(saved.get("done", {}))
        self.retired = set(saved.get("retired", ()))
        self.current = dict(saved.get("current", {}))

    def snapshot(self):
        """返回可纳入单次事件检查点的状态。"""
        return {
            "intents": {k: v.model_dump(mode="json") for k, v in self.intents.items()},
            "done": self.done.copy(),
            "retired": sorted(self.retired),
            "current": self.current.copy(),
        }

    def add(self, actions):
        """同一客户身份只允许同一金融动作。"""
        added = []
        for item in actions or ():
            intent = OrderIntent.model_validate(item)
            prior = self.intents.get(intent.client_order_id)
            if prior is None:
                self.intents[intent.client_order_id] = intent
                added.append(intent)
            elif prior != intent:
                raise ValueError("order_action_identity_conflict")
        return added

    def expire(self, session, tickets):
        """每个票号仅按当前有效期撤销，历史动作不再产生撤单。"""
        changed = False
        for ticket, key in self.current.items():
            receipt = tickets[ticket]
            if session.clock.now() >= self.intents[
                key
            ].expires_at and receipt.state in {"open", "partially_filled"}:
                session.cancel_order(ticket)
                result = session.order_status(ticket, receipt.request)
                if result.state not in {"filled", "canceled"}:
                    raise ValueError("到期委托终态尚未核实")
                tickets[ticket] = result
                changed = True
        return changed

    def stop_pending(self):
        """永久撤下尚未发送的普通动作，只保留建立或调整减仓止损的指令。"""
        protection = []
        for key, intent in self.intents.items():
            if key in self.done or key in self.retired:
                continue
            if (
                intent.reduce_only
                and intent.order_type == "stop"
                and intent.action in {"submit", "replace"}
            ):
                protection.append(intent)
            else:
                self.retired.add(key)
        return protection

    def advance(
        self,
        session,
        tickets,
        symbols,
        *,
        stopping=False,
        before_submit=None,
        on_error=None,
    ):
        """按最新事实推进生效的动作，同票修改的控制权在成功回执后转移。"""
        if stopping:
            self.stop_pending()
        for key, intent in sorted(
            self.intents.items(), key=lambda item: item[1].action != "cancel"
        ):
            if key in self.done or key in self.retired:
                continue
            now = session.clock.now()
            if intent.symbol not in symbols:
                raise ValueError("订单标的越出冻结范围")
            if now < intent.effective_at:
                continue
            deps = intent.after_client_order_ids
            if any(p not in self.intents for p in deps):
                raise ValueError("缺少金融动作的先决身份")
            if now >= intent.expires_at:
                if (
                    intent.reduce_only and not intent.condition
                ) or intent.action != "submit":
                    raise ValueError("保护或维护动作过期，须核对账户")
                result = BrokerOrderStatus(
                    order_id="expired:" + key,
                    request=intent.to_broker_request(intent.effective_at),
                    state="canceled",
                )
            else:
                if any(p not in self.done for p in deps):
                    continue
                if any(
                    tickets[self.done[p]].state
                    not in {"filled", "canceled", "rejected"}
                    for p in deps
                ):
                    continue
                for parent in deps:
                    state = tickets[self.done[parent]].state
                    expected = (
                        {"filled", "canceled"}
                        if self.intents[parent].action == "cancel"
                        else {"filled"}
                    )
                    if state not in expected:
                        raise ValueError("先决委托未实现预期终态，后继动作停止")
                target = self.done.get(intent.target_client_order_id)
                if intent.action != "submit" and target is None:
                    pending = self.intents.get(intent.target_client_order_id)
                    if intent.action != "cancel" or pending is None:
                        raise ValueError("撤改动作缺少原票回执")
                    target = "local:" + pending.client_order_id
                    tickets[target] = BrokerOrderStatus(
                        order_id=target,
                        request=pending.to_broker_request(pending.effective_at),
                        state="canceled",
                    )
                    self.done[pending.client_order_id] = target
                if intent.action == "cancel":
                    result = tickets[target]
                    if result.state in {"open", "partially_filled"}:
                        session.cancel_order(target)
                        result = session.order_status(target, result.request)
                    if result.state not in {"filled", "canceled", "rejected"}:
                        raise ValueError("撤单终态尚未核实")
                else:
                    request = intent.to_broker_request(now)
                    if intent.action == "replace":
                        if tickets[target].state not in {"open", "partially_filled"}:
                            raise ValueError("改单的原票已终结")
                        request = request.model_copy(
                            update={"replaces_order_id": target}
                        )
                    if before_submit is not None:
                        before_submit(request)
                    try:
                        result = session.submit_order(
                            request, allow_halted_reduction=stopping
                        )
                    except Exception as error:
                        if on_error is not None:
                            on_error(request, error)
                        raise
                    if target and result.order_id != target:
                        raise ValueError("同票修改返回不同票号，须核对账户")
            tickets[result.order_id] = result
            self.done[key] = result.order_id
            if intent.action != "cancel":
                self.current[result.order_id] = key
            yield result
