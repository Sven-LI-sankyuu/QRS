"""读取同一 IBKR 会话的实时报价、成交和独立费用回报。

成交与费用分别成事实，迟到费用不改写已有成交。原始回调由会话保存；本模块
不估算成交或费用，不用行情时间更新静止报价，不创建另一条下单连接。
"""

import math
import queue
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from qrs.brokers.accounts.read_timing import measure_read
from qrs.brokers.contracts import (
    AccountSnapshotChanged,
    BrokerQuote,
    BrokerStatementEntry,
)

from .execution_history import ExecutionHistory, commission
from .ibkr_session import execution_time


class NativeIbkrFacts:
    """为未注入专属数据源的标准部署提供官方会话事实。"""

    def __init__(self, session, adapter):
        """报价请求、费用和其他原始事件均保留稳定身份。"""
        self.session, self.adapter = session, adapter
        self.requests, self.fees, self.events = {}, {}, []
        self.now = lambda: datetime.now(UTC)
        self.history = None

    def bind_history(self, database, clock):
        """部署会话把执行账本绑定到已经隔离的实际账户数据库。"""
        self.now = clock.now
        self.history = ExecutionHistory(
            database,
            self.adapter,
            self.adapter.execution_reports,
            self.adapter.report_timezone,
        )

    def day_start(self, now):
        """按已配置的账户交易日时区读取当日窗口。"""
        if not self.adapter.execution_timezone:
            raise ValueError("IBKR 原生成交需要 execution_timezone 指定账户交易日时区")
        return (
            now.astimezone(ZoneInfo(self.adapter.execution_timezone))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .astimezone(UTC)
        )

    def quote(self, symbol):
        """核验实时类型与双边实际接收时间，拒绝延迟、缺失和陈旧报价。"""
        if symbol not in self.requests:
            self.adapter.symbol_spec(symbol)
            instrument = self.adapter.instruments[symbol]
            self.session.reserve_market_subscriptions(0, total=len(self.requests) + 1)
            self.session.request_sequence += 1
            request = self.session.request_sequence
            self.requests[symbol] = request
            self.session.subscribe(
                request, self.adapter.executor.contracts[instrument.con_id], 1
            )
        request = self.requests[symbol]
        deadline = time.monotonic() + 15
        renewed = False
        with self.session.condition:
            while True:
                row = self.session.quotes.get(request, {})
                errors = self.session.request_errors.get(request, [])
                if errors:
                    raise RuntimeError(
                        f"IBKR 实时报价失败，代码 {[e['code'] for e in errors]}"
                    )
                if row.get("data_type") not in {None, 1}:
                    raise ValueError("IBKR 未提供实时行情，禁止使用冻结或延迟报价")
                bid, ask = (
                    row.get("prices", {}).get("1"),
                    row.get("prices", {}).get("2"),
                )
                if row.get("data_type") == 1 and bid and ask:
                    prices = [bid["price"], ask["price"]]
                    if (
                        all(math.isfinite(p) and p > 0 for p in prices)
                        and prices[0] <= prices[1]
                    ):
                        observed = min(
                            datetime.fromisoformat(p["received_at"]) for p in (bid, ask)
                        )
                        if 0 <= (datetime.now(UTC) - observed).total_seconds() <= 30:
                            return BrokerQuote(
                                symbol=symbol,
                                bid=str(prices[0]),
                                ask=str(prices[1]),
                                observed_at=observed,
                            )
                        if not renewed:
                            self.session.client.cancelMktData(request)
                            self.session.quotes.pop(request, None)
                            self.session.reserve_market_subscriptions(
                                0, total=len(self.requests)
                            )
                            self.session.request_sequence += 1
                            request = self.session.request_sequence
                            self.requests[symbol] = request
                            instrument = self.adapter.instruments[symbol]
                            self.session.subscribe(
                                request,
                                self.adapter.executor.contracts[instrument.con_id],
                                1,
                            )
                            renewed = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{symbol} 缺少新鲜实时双边报价")
                self.session.condition.wait(min(remaining, 0.25))

    def _drain(self):
        """费用保留原币种与数额；其他事件交还持续运行入口消费。"""
        while True:
            try:
                kind, payload = self.session.output.get_nowait()
            except queue.Empty:
                break
            if kind == "broker_fee":
                identity = payload["exec_id"]
                previous = self.fees.get(identity)
                if previous is not None and previous != payload:
                    raise ValueError("IBKR 同一成交费用发生冲突")
                self.fees[identity] = payload
            else:
                self.events.append((kind, payload))

    def confirmed_executions(self, tickets, seen):
        """按原票和永久编号选出同账户新成交。校验、落账和回调均在账户线程完成。"""
        session = self.session
        rows = []
        with session.condition:
            if (
                session.failure
                or session.transport_lost
                or not session.client.isConnected()
            ):
                reason = getattr(session, "transport_failure", None)
                raise ConnectionError(
                    reason
                    if reason and reason == session.failure
                    else "成交回报连接不可用"
                )
            for identity, raw in session.executions.items():
                if "ibkr-execution:" + identity in seen:
                    continue
                key = f"{raw['client_id']}:{raw['order_id']}"
                if (
                    key not in tickets
                    or raw["client_id"] != self.adapter.config.client_id
                ):
                    continue
                req = tickets[key].request
                original = req.original_client_id or req.client_order_id
                if not raw.get("order_ref") or raw["order_ref"] != original:
                    continue
                if (
                    not raw.get("perm_id")
                    or raw["perm_id"] <= 0
                    or session.verified_orders.get(raw["order_id"], raw["perm_id"])
                    != raw["perm_id"]
                    or raw["contract"]["conId"]
                    != self.adapter.instruments[req.symbol].con_id
                    or raw["side"] != {"buy": "BOT", "sell": "SLD"}[req.side]
                    or identity not in session.execution_origins
                ):
                    raise ValueError("原成交与委托的合约、方向或永久编号不符")
                rows.append(raw)
            if not rows:
                return []
            fees = {
                v["exec_id"]: session.account_fees[v["exec_id"]]
                for v in rows
                if v["exec_id"] in session.account_fees
            }
        now = self.now()
        return self.statements(
            self.day_start(now),
            now + timedelta(microseconds=1),
            complete_snapshot=dict(
                executions=rows, execution_fees=fees, completed_at=now.isoformat()
            ),
            live_only=True,
        )

    def statements(self, start, end, *, complete_snapshot=None, live_only=False):
        """使用官方成交回报和独立费用；不把费用缺失写成零。"""
        now = self.now()
        boundary = self.day_start(now)
        if end > now + timedelta(microseconds=1):
            raise ValueError("IBKR 不能认证未来的成交区间")
        if start < boundary and self.history is None:
            raise ValueError(
                "IBKR 原生会话只覆盖当日成交窗口，缺少历史覆盖 "
                f"[{start.isoformat()}, {min(end, boundary).isoformat()})"
            )
        self._drain()
        with measure_read("statement_snapshot"):
            snapshot = (
                complete_snapshot
                if complete_snapshot is not None
                else (self.session.snapshot() if end > boundary else {"executions": []})
            )
        self._drain()
        if self.day_start(self.now()) != boundary:
            raise AccountSnapshotChanged("IBKR 查询跨过交易日边界，请按新窗口重新核对")
        for identity, fee in snapshot.get("execution_fees", {}).items():
            if self.fees.setdefault(identity, fee) != fee:
                raise ValueError("IBKR 同一成交费用发生冲突")
        result = []
        native = {}
        for raw in snapshot["executions"]:
            at = execution_time(raw["broker_time"])
            if not max(start, boundary) <= at < end:
                continue
            if raw["contract"]["secType"] not in {"STK", "CASH"}:
                raise ValueError("不支持的 IBKR 成交资产类型")
            quantity, price = Decimal(str(raw["quantity"])), Decimal(str(raw["price"]))
            if quantity <= 0 or price <= 0 or not raw["exec_id"]:
                raise ValueError("IBKR 成交数量、价格或执行身份无效")
            sign = {"BOT": 1, "SLD": -1}[raw["side"]]
            identity = raw["exec_id"]
            reference = (
                raw.get("order_ref") or None
                if raw["client_id"] == self.adapter.config.client_id
                else None
            )
            if raw["contract"]["secType"] == "CASH":
                from .currency_execution import currency_execution

                contract = raw["contract"]
                entry = currency_execution(
                    pair=contract["symbol"] + "." + contract["currency"],
                    counter=contract["currency"],
                    quantity=sign * quantity,
                    rate=price,
                    proceeds=-sign * quantity * price,
                    entry_id="ibkr-execution:" + identity,
                    occurred_at=at,
                    source="ibkr_gateway_execution",
                    client_order_id=reference,
                    order_id=f"{raw['client_id']}:{raw['order_id']}",
                )
            else:
                entry = BrokerStatementEntry(
                    entry_id="ibkr-execution:" + identity,
                    occurred_at=at,
                    kind="fill",
                    currency=raw["contract"]["currency"],
                    cash_amount=-sign * quantity * price,
                    symbol=self.adapter.source_symbol(raw["contract"]),
                    quantity=sign * quantity,
                    price=price,
                    notional=quantity * price,
                    commission=None,
                    source="ibkr_gateway_execution",
                    client_order_id=reference,
                    order_id=f"{raw['client_id']}:{raw['order_id']}",
                )
            native[entry.entry_id] = dict(
                conId=raw["contract"].get("conId"),
                raw_time=raw["broker_time"],
                reference=raw.get("order_ref"),
                precision="second",
                observed=snapshot.get("completed_at"),
            )
            result.append(entry)
            fee = self.fees.get(identity)
            if fee is not None:
                amount = Decimal(str(fee["commission"]))
                result.append(
                    commission(
                        result[-1], amount, fee["currency"], "ibkr_gateway_commission"
                    )
                )
        if live_only:
            self.history._live(result, self.now(), {}, native)
            return [v for v in result if v.kind == "fill"]
        if self.history is not None:
            return self.history.read(
                start, end, boundary, result, self.now(), self.fees, native=native
            )
        return result

    def close(self):
        """只撤销本对象申请的行情订阅，账户连接由适配器释放。"""
        for request in self.requests.values():
            self.session.client.cancelMktData(request)
        self.requests.clear()
