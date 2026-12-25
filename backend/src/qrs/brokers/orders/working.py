"""保存原生引擎无法表达的有效期、动作依赖和同票修改历史。"""

from graphlib import CycleError, TopologicalSorter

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

        if saved and set(saved) != {"intents", "done", "retired", "current"}:
            raise ValueError("订单动作检查点结构不完整")
        if not (self.done.keys() | self.retired) <= self.intents.keys() or any(
            self.done.get(key) != ticket or self.intents[key].action == "cancel"
            for ticket, key in self.current.items()
        ):
            raise ValueError("订单动作检查点身份不符")
        self._validate_dependencies(self.intents)

    @staticmethod
    def _validate_dependencies(intents):
        """核对客户身份、先决动作及撤改目标，完整通过以后才允许后续执行。"""
        graph = TopologicalSorter()
        for key, item in intents.items():
            parents = set(item.after_client_order_ids)
            if item.target_client_order_id:
                target = intents.get(item.target_client_order_id)
                if (
                    not target
                    or target.symbol != item.symbol
                    or target.side != item.side
                    or target.action == "cancel"
                ):
                    raise ValueError("撤改动作目标不一致")
                parents.add(item.target_client_order_id)
            if item.client_order_id != key or not parents <= intents.keys():
                raise ValueError("金融动作身份与先决关系不一致")
            graph.add(key, *parents)
        try:
            graph.prepare()
        except CycleError as exc:
            raise ValueError("金融动作依赖成环") from exc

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
        added = {}
        for item in actions or ():
            intent = OrderIntent.model_validate(item)
            key = intent.client_order_id
            prior = self.intents.get(key) or added.get(key)
            if prior is None:
                added[key] = intent
            elif prior != intent:
                raise ValueError("order_action_identity_conflict")
        if added:
            self._validate_dependencies(self.intents | added)
            self.intents.update(added)
        return list(added.values())

    def expire(self, session, tickets):
        """每个票号仅按当前有效期撤销，历史动作不再产生撤单。"""
        changed = False
        for ticket, key in self.current.items():
            receipt = tickets[ticket]
            if receipt.request.persistent_protection:
                continue
            if session.clock.now() >= self.intents[
                key
            ].expires_at and receipt.state in {"open", "partially_filled"}:
                session.cancel_order(ticket, request=receipt.request)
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

    def _dependency_ready(self, parent, child, session, tickets):
        """普通动作等成交，撤单等撤销，缩减保护等同票新条款获确认。"""
        if parent in self.retired:
            raise ValueError("先决动作已失效")
        if parent not in self.done:
            return False
        ticket = self.done[parent]
        receipt = tickets[ticket]
        predecessor = self.intents[parent]
        if (
            predecessor.action == "replace"
            and predecessor.reduce_only
            and predecessor.order_type == "stop"
        ):
            if (
                self.current.get(ticket) != parent
                or receipt.request.client_order_id != parent
            ):
                raise ValueError("保护修改已被其他条款取代")
            confirmed = session.order_status(ticket, receipt.request)
            if (
                confirmed.state not in {"open", "partially_filled"}
                or confirmed.filled_quantity != receipt.filled_quantity
                or confirmed.filled_quantity >= confirmed.request.quantity
            ):
                raise ValueError("保护修改后发生成交或失效，须重新核对净持仓")
            return True
        if receipt.state in {"open", "partially_filled"}:
            return False
        expected = "canceled" if predecessor.action == "cancel" else "filled"
        if receipt.state != expected:
            raise ValueError("先决委托未实现预期终态，后继动作停止")
        if (
            predecessor.action == "cancel"
            and receipt.request.persistent_protection
            and child.symbol == receipt.request.symbol
            and child.reduce_only
            and child.quantity > receipt.request.quantity - receipt.filled_quantity
        ):
            raise ValueError("撤保护前已有成交，禁止按旧数量退出")
        return True

    def advance(
        self,
        session,
        tickets,
        symbols,
        *,
        stopping=False,
        protection_only=False,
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
            if protection_only and not (
                intent.action in {"submit", "replace"}
                and intent.reduce_only
                and intent.order_type == "stop"
            ):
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
                if not all(
                    self._dependency_ready(p, intent, session, tickets) for p in deps
                ):
                    continue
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
                    if result.request.persistent_protection and any(
                        key in child.after_client_order_ids
                        and child.symbol == intent.symbol
                        and child.reduce_only
                        and child.quantity
                        > result.request.quantity - result.filled_quantity
                        for child in self.intents.values()
                    ):
                        self.retired.add(key)
                        raise ValueError("撤保护前已有成交，须重新核对净持仓")
                    if result.state in {"open", "partially_filled"}:
                        before = result.filled_quantity
                        session.cancel_order(target, request=result.request)
                        result = session.order_status(target, result.request)
                        if (
                            result.request.persistent_protection
                            and before != result.filled_quantity
                        ):
                            # 先交付成交与撤单，再阻断依赖旧仓位的动作。
                            self.retired.add(key)
                    if result.state not in {"filled", "canceled", "rejected"}:
                        raise ValueError("撤单终态尚未核实")
                else:
                    request = intent.to_broker_request(now)
                    if intent.action == "replace":
                        if tickets[target].state not in {"open", "partially_filled"}:
                            raise ValueError("改单的原票已终结")
                        request = request.model_copy(
                            update={
                                "replaces_order_id": target,
                                "original_client_id": tickets[
                                    target
                                ].request.original_client_id
                                or tickets[target].request.client_order_id,
                            }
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
                    if target:
                        if result.order_id != target:
                            raise ValueError("同票修改返回不同票号，须核对账户")
                        if result.state in {"rejected", "canceled"}:
                            self.retired.add(key)
                            raise ValueError("同票修改未生效，保留原票并核查保护缺口")
                        if result.request != request:
                            raise ValueError("同票修改条款未确认")
                        result = session.order_status(target, request)
                        if result.request != request or result.state not in {
                            "open",
                            "partially_filled",
                            "filled",
                        }:
                            raise ValueError("同票修改尚未回读确认")
            tickets[result.order_id] = result
            self.done[key] = result.order_id
            if intent.action != "cancel":
                self.current[result.order_id] = key
            yield result
