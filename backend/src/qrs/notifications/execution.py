"""独立账户的单向通知投影。按已提交事实重放，交给统一发件箱，完全不接触账户控制或网关。"""

import hashlib
from datetime import timedelta

from qrs.execution.ledger import Ledger
from qrs.execution.query import Reader

from . import emit_notification
from .contracts import NotificationEvent, NotificationPayload
from .incidents import advance_incident
from .settings import Subscription


class Evidence(Ledger):
    """观察者单独归约原件。每个通知使用可重算身份，故障恢复依赖后续核实。"""

    def __init__(self, store):
        """一次冷启动从账本重建事故状态，同次恢复不重投。"""
        if not store.readonly:
            raise PermissionError("通知只接受只读账本")
        self.origin = None
        self.incidents = {}
        self.unknown = set()
        self.pending_events = []
        super().__init__(store)

    def _event(self, key, title, summary, *, alarm=False, recovery=False, **fields):
        """事件身份只取已提交批次和业务责任，避免包含外部账号、请求地址及券商密钥。"""
        name = "execution-" + self.origin
        identity = f"{name}:{self.store.sequence}:{key}"
        self.pending_events.append(
            NotificationEvent(
                event_id=identity,
                dedupe_key=identity,
                environment=self.scope.environment,
                deployment_id=name,
                category="health_alert" if alarm else "order",
                alert_tier="L0" if alarm else "L1",
                severity="error" if alarm and not recovery else "info",
                title=title,
                created_at=self.at,
                expires_at=self.at + timedelta(hours=6),
                payload=NotificationPayload(
                    summary=summary,
                    metadata=dict(
                        account_responsibility=True,
                        release=self.release,
                        broker=self.scope.broker,
                        sequence=self.store.sequence,
                        **fields,
                    ),
                ),
            )
        )

    def _check(self, key, failing, summary, *, immediate=True):
        """已确认故障立刻报告。恢复遵循独立核验窗口，单次读回只进入恢复观察。"""
        current, edge = advance_incident(
            self.incidents.get(key, {}), failing, self.at, immediate=immediate
        )
        self.incidents[key] = current
        if edge:
            group = f"execution:{self.origin}:{key}:{current['incident_seq']}"
            recovery = edge == "recovered"
            self._event(
                f"{key}:{edge}",
                "账户核验已恢复" if recovery else "账户风险待核实",
                summary,
                alarm=True,
                recovery=recovery,
                incident_id=group + ":" + edge,
                incident_group=group,
                subtype="recovery" if recovery else edge,
                started_at=current["started_at"],
            )

    def _orders(self):
        """未知结果逐动作核实。部分回读后，其余动作继续保留各自的故障与占用。"""
        pending = {o.pending.action: o.pending for o in self.working() if o.pending}
        self.unknown.intersection_update(pending)
        unresolved = {
            f"orders:{hashlib.sha256(action.encode()).hexdigest()[:24]}": pending[
                action
            ]
            for action in self.unknown
        }
        previous = {
            key
            for key, state in self.incidents.items()
            if key.startswith("orders:") and state["state"] != "healthy"
        }
        for key in sorted(previous | unresolved.keys()):
            request = unresolved.get(key)
            token = key[-10:]
            self._check(
                key,
                request is not None,
                f"{request.symbol} 请求 {token} 写入结果待查原单"
                if request
                else f"请求 {token} 写入结果已核清",
            )

    def restore(self, batch):
        """费用与成交同批时合并，后到时按原票独立补报。核实与解除限制分别保留。"""
        if self.origin is None:
            self.origin = self.store.digest.hex()[:24]
        kinds = {k for k, _ in batch["events"]}
        if "restored" in kinds:
            # 上轮可能只留下写前依据。同批新发的保护不属于上一次失联。
            self.unknown.update(o.pending.action for o in self.working() if o.pending)
        super().restore(batch)
        entries = {d["fact"]["entry_id"] for k, d in batch["events"] if k == "fill"}
        for index, (kind, data) in enumerate(batch["events"]):
            if kind == "gap" and data["late"] and data["previous"] and not data["qty"]:
                # 超时按当段回报判定。是否仍有缺口按本批最终持仓判定。
                symbol = data["symbol"]
                remaining = self.positions[data["owner"], symbol].gap_qty
                current = (
                    f"当前保护缺口 {remaining} 股，账户值守人须核对原票和逐笔"
                    if remaining
                    else "缺口已核清"
                )
                self._check(
                    f"protection:{data['owner']}:{symbol}",
                    True,
                    f"{symbol} 有 {data['previous']} 股保护确认超时，{current}",
                )
            if kind == "unknown":
                self.unknown.add(data["action"])
            if kind not in {"fill", "fee"}:
                continue
            entry = data["fact"]["entry_id"]
            if kind == "fee" and (entry in entries or entry not in self.fills):
                continue
            fill = self.fills[entry]
            owner = self.orders[fill.ref].owner
            fee = self.fees.get(entry)
            cost = f"费用 {fee.amount} USD" if fee else "费用待核"
            self._event(
                f"{kind}:{index}",
                "成交入账" if kind == "fill" else "成交费用已核",
                f"{fill.symbol} {fill.quantity:+d} 股，价格 {fill.price} USD，{cost}",
                subtype=kind,
                symbol=fill.symbol,
                owner=owner,
                quantity=fill.quantity,
                price=str(fill.price),
                fee=str(fee.amount) if fee else None,
                reference=fill.ref,
                execution_at=fill.at.isoformat(),
            )
        if kinds & {"snapshot", "mismatch", "restored"}:
            # 对端整户列表暂时落后时，交易已受限。二次核验才可确认故障或解除。
            checking = (
                not self.trusted
                and "mismatch" not in kinds
                and any(
                    k == "snapshot" and d.get("reason") == "older_open_order"
                    for k, d in batch["events"]
                )
            )
            self._check(
                "balance",
                None if checking else not self.trusted,
                "资金、原票与仓位已核清" if self.trusted else "账户核对未通过",
            )
        if kinds & {
            "unknown",
            "report",
            "refused",
            "unwritten",
            "snapshot",
            "restored",
        }:
            self._orders()
        if kinds & {"gap", "wait", "snapshot", "report", "revoke", "control"}:
            for lot in self.positions.values():
                key = f"protection:{lot.owner}:{lot.symbol}"
                if not lot.gap_qty and key not in self.incidents:
                    continue
                failed = bool(lot.gap_qty)
                overdue = failed and self.at >= lot.gap_deadline
                restricted = lot.protection_timeout(self.at)
                immediate = bool(restricted or lot.revoked or self.all_stopped)
                if (
                    failed
                    and not immediate
                    and self.incidents.get(key, {}).get("state") == "recovering"
                ):
                    # 期限内再次等待原票核实，先打断连续恢复计时。
                    self._check(key, None, "")
                    continue
                summary = (
                    f"{lot.symbol} 保护缺口 {lot.gap_qty} 股"
                    if failed
                    else f"{lot.symbol} 原仓保护责任已核清"
                )
                if restricted:
                    phase = "确认超时" if overdue else "写出期限已到"
                    step = {
                        "verify_quantity": "核清逐笔和剩余数量",
                        "verify_original": "先核对原票和在途卖出量",
                        "review_permission": "检查禁写或撤权范围",
                        "review_reduction": "按最新权限复核人工减仓",
                    }[self.protection_resolution(lot)]
                    summary += f"，{phase}，已限制新增风险。{step}"
                self._check(key, failed, summary, immediate=immediate)


def observe(resources, release, *, outbox=False):
    """逐轮校验全部新增记录，再输出事件或提交统一发件箱。写箱失败中止，重启按稳定身份核重。"""
    reader = Reader(resources.settings, resources.ledger, Evidence)
    try:
        while True:
            book = reader.refresh()
            if book.release != release:
                raise ValueError("观察目标已换版，请核对当前发布")
            for event in book.pending_events:
                if outbox:
                    # 本地模拟只允许验证事件与去重，配置热更新也不能向外部渠道投递。
                    subscription = (
                        Subscription(enabled=False)
                        if book.scope.broker == "paper_sim"
                        else None
                    )
                    emit_notification(
                        event, settings=resources.settings, subscription=subscription
                    )
            yield dict(
                sequence=book.store.sequence,
                release=book.release,
                events=book.pending_events,
                current={
                    k: v["state"]
                    for k, v in book.incidents.items()
                    if v["state"] != "healthy"
                },
            )
            book.pending_events = []
    finally:
        reader.close()
