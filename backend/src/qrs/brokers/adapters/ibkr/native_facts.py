"""读取同一 IBKR 会话的实时报价、成交和独立费用回报。

成交与费用分别成事实，迟到费用不改写已有成交。原始回调由会话保存；本模块
不估算成交或费用，不用行情时间更新静止报价，不创建另一条下单连接。
"""

import math
import queue
import time
from datetime import UTC, datetime
from decimal import Decimal

from qrs.brokers.contracts import BrokerQuote, BrokerStatementEntry

from .ibkr_session import execution_time


class NativeIbkrFacts:
    """为未注入专属数据源的标准部署提供官方会话事实。"""

    def __init__(self, session, adapter):
        """报价请求、费用和其他原始事件均保留稳定身份。"""
        self.session, self.adapter = session, adapter
        self.requests, self.fees, self.events = {}, {}, []
        self.window_start = datetime.now(UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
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

    def statements(self, start, end):
        """使用官方成交回报和独立费用；不把费用缺失写成零。"""
        if start < self.window_start:
            raise ValueError(
                "原生会话只覆盖当日成交窗口，历史流水须使用官方报表源；"
                "当前会话须显式冻结 observation.statement_start"
            )
        self._drain()
        snapshot = self.session.snapshot()
        self._drain()
        result = []
        for raw in snapshot["executions"]:
            at = execution_time(raw["broker_time"])
            if not start <= at < end:
                continue
            if raw["contract"]["secType"] != "STK":
                raise ValueError("当前标准 IBKR 成交流只开放已验证的股票现金规则")
            quantity, price = Decimal(str(raw["quantity"])), Decimal(str(raw["price"]))
            sign = {"BOT": 1, "SLD": -1}[raw["side"]]
            identity = raw["exec_id"]
            reference = (
                self.session.owned.get(raw["order_id"])
                if raw["client_id"] == self.adapter.config.client_id
                else None
            )
            result.append(
                BrokerStatementEntry(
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
            )
            fee = self.fees.get(identity)
            if fee is not None:
                amount = Decimal(str(fee["commission"]))
                result.append(
                    BrokerStatementEntry(
                        entry_id="ibkr-fee:" + identity,
                        occurred_at=at,
                        kind="fee",
                        currency=fee["currency"],
                        cash_amount=-amount,
                        commission=amount,
                        source="ibkr_gateway_commission",
                        linked_entry_id="ibkr-execution:" + identity,
                        client_order_id=reference,
                        order_id=f"{raw['client_id']}:{raw['order_id']}",
                    )
                )
        return result

    def close(self):
        """只撤销本对象申请的行情订阅，账户连接由适配器释放。"""
        for request in self.requests.values():
            self.session.client.cancelMktData(request)
        self.requests.clear()
