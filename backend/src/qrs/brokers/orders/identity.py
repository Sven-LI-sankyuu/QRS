"""从同一账户的原始请求和回执重建订单关联，短票只作券商寻址。"""

import json
from collections import defaultdict

from qrs.brokers.contracts import BrokerOrderStatus


class OrderBook:
    """同票修改只推进原单条款，保留每次动作和不同原单各自的回报。"""

    def __init__(self, db):
        """按登记顺序读取原件。无法唯一解释的旧修改不能猜测归属。"""
        self.actions = {}
        self.roots = {}
        self.current = {}
        self.tickets = defaultdict(set)
        for client, raw, response in db.execute(
            "SELECT client_id,request,result FROM broker_submissions WHERE result IS "
            "NOT NULL ORDER BY rowid"
        ):
            status = BrokerOrderStatus.model_validate_json(response)
            req = status.request
            if req.client_order_id != client or req.model_dump(
                mode="json"
            ) != json.loads(raw):
                raise ValueError("原票请求与回执身份或条款不一致")
            root = client
            if req.replaces_order_id and status.order_id == req.replaces_order_id:
                root = self.for_change(req)
            self.actions[client] = status
            self.roots[client] = root
            self.tickets[status.order_id].add(root)
            if root == client or status.state != "rejected":
                self.current[root] = status

    def for_change(self, request):
        """新动作带原始引用，历史动作必须在当时有唯一可验证的来源。"""
        candidates = self.tickets[request.replaces_order_id]
        if request.original_client_id:
            candidates = candidates & {request.original_client_id}
        if len(candidates) != 1:
            raise ValueError("改单缺少唯一原单引用")
        root = next(iter(candidates))
        prior = self.current[root].request
        if any(
            getattr(prior, k) != getattr(request, k)
            for k in ("symbol", "side", "order_type", "time_in_force", "reduce_only")
        ):
            raise ValueError("改单改变原单固定条款")
        return root

    def resolve(self, ticket, request=None, *, client=None):
        """指定客户身份时验证其最新条款，否则仅接受唯一原单。"""
        if request is not None:
            client = request.client_order_id
        roots = self.tickets[ticket]
        if client is not None:
            roots = roots & {self.roots.get(client)}
        if len(roots) != 1:
            raise ValueError("原票缺失或短票不唯一，请指定客户订单身份")
        root = next(iter(roots))
        if request is not None and self.current[root].request != request:
            raise ValueError("原单条款已变更")
        return root

    def cancellation(self, db, root):
        """验证留存的撤单归属。旧短票记录只有可证客户身份时才允许复用。"""
        ticket = self.current[root].order_id
        key = ticket + ":" + root
        matches = []
        for identity, raw in db.execute(
            "SELECT order_id,result FROM broker_cancellations WHERE order_id IN (?,?)",
            (key, ticket),
        ):
            body = json.loads(raw) if raw else {}
            ref = body.get("intent_id") or body.get("request", {}).get(
                "client_order_id"
            )
            if identity == ticket:
                owner = self.resolve(ticket, client=ref)
                if owner != root:
                    continue
            if ref and self.roots.get(ref) != root:
                raise ValueError("撤单回报属于其他原单")
            matches.append((identity, raw))
        if len(matches) > 1:
            raise ValueError("同一原单存在冲突撤单记录")
        return matches[0] if matches else (key, None)

    def fills(self, entries, root):
        """缺失客户身份不能以同号回填；出现矛盾必须阻断核销。"""
        ticket = self.current[root].order_id
        for row in entries:
            if row.kind != "fill":
                continue
            if row.order_id == ticket and not row.client_order_id:
                raise ValueError("成交缺少原单引用")
            if self.roots.get(row.client_order_id) != root:
                continue
            if row.order_id != ticket:
                raise ValueError("成交与原单票号冲突")
            yield row
