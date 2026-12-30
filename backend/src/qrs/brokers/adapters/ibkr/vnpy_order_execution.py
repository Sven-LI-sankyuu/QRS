"""把通用交易意图转换为官方 IBKR API 订单并保留稳定身份。

VN.py 提供连接与事件基础设施，订单字段在本模块显式构造，使 `orderRef`、整数数量、
订单时效和保护性止损不受官方适配器默认时间字符串及固定 DAY 行为限制。TWS API
明确拒绝碎股，本模块在调用券商前执行同一限制。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from ibapi.contract import Contract
from ibapi.order import Order

from qrs.brokers.contracts import BrokerOrderRequest


def build_ibkr_order(
    request: BrokerOrderRequest, account: str, order_id: int, client_id: int
) -> Order:
    """仅做报文映射，期限、理由和策略身份留在原始意图。"""
    if request.arca_session:
        raise ValueError("IBKR 未授权交易所延长时段路由")
    if not account or order_id <= 0 or client_id <= 0:
        raise ValueError("IBKR 账户或订单身份无效")
    if request.quantity != request.quantity.to_integral_value():
        raise ValueError("IBKR TWS API 不支持碎股订单，数量必须为整数")
    order = Order()
    order.orderId = order_id
    order.clientId = client_id
    order.account = account
    order.action = request.side.upper()
    order.totalQuantity = request.quantity
    order.orderType = {"market": "MKT", "limit": "LMT", "stop": "STP"}[
        request.order_type
    ]
    if request.limit_price is not None:
        order.lmtPrice = float(request.limit_price)
    if request.stop_price is not None:
        order.auxPrice = float(request.stop_price)
    order.tif = request.time_in_force.upper()
    order.outsideRth = False
    order.orderRef = request.client_order_id
    order.transmit = True
    return order


class ConnectedIbkrExecutionApi(Protocol):
    """约束执行器需要的已连接 IBKR 会话接口。"""

    account: str
    clientid: int
    orderid: int
    client: Any

    def register_submission(self, order_id: int, intent_id: str) -> None:
        """在发送前登记券商订单与稳定意图的绑定。"""
        ...


@dataclass(frozen=True)
class PreparedOrder:
    """实际券商调用及其发送前可持久化的完整身份。"""

    intent_id: str
    identity: dict[str, Any]
    contract: Contract
    order: Order


class VnpyIbkrOrderExecutor:
    """在单一已核对账户会话内执行通用订单意图。"""

    def __init__(
        self,
        api: ConnectedIbkrExecutionApi,
        contracts: dict[int, Contract],
    ) -> None:
        """保存会话和已经通过资格查询的合约映射。"""
        self.api = api
        self.contracts = dict(contracts)
        self.bindings: dict[str, dict[str, Any]] = {}
        self.price_rules: dict[int, list[tuple[float, float]]] = {}

    def validate_price(self, con_id: int, price: float) -> None:
        """有券商价格阶梯时按当前价格选取增量并拒绝非法价格。"""
        rules = self.price_rules.get(con_id)
        if rules is None:
            raise ValueError(f"缺少 IBKR 市场价格规则: {con_id}")
        eligible = [(edge, step) for edge, step in rules if edge <= price]
        if not eligible:
            raise ValueError("价格不在 IBKR 市场规则范围内")
        step = Decimal(str(max(eligible)[1]))
        if step <= 0 or Decimal(str(price)) % step:
            raise ValueError("委托价格不符合 IBKR 当前价格增量")

    def prepare(
        self, request: BrokerOrderRequest, con_id: int, *, original=None
    ) -> PreparedOrder:
        """为新单分配票号，改单只用已由当前客户号核实的原票与根引用。"""
        contract = self.contracts[con_id]
        if contract.conId != con_id or contract.symbol != request.symbol:
            raise ValueError("委托与已核实合约不符")
        if request.client_order_id in self.bindings:
            raise ValueError("IBKR 客户订单已发送，需核对券商结果")
        for price in (request.limit_price, request.stop_price):
            if price is not None:
                self.validate_price(con_id, price)
                if Decimal(str(float(price))) != price:
                    raise ValueError("IBKR 报文会损失价格精度")
        reference = request.client_order_id
        if request.replaces_order_id:
            previous = original
            if (
                previous is None
                or request.replaces_order_id
                != f"{previous['client_id']}:{previous['order_id']}"
            ):
                raise ValueError("缺少当前原票")
            if (
                previous["con_id"] != con_id
                or previous["client_id"] != self.api.clientid
                or previous["side"] != request.side
                or previous["time_in_force"] != request.time_in_force.upper()
            ):
                raise ValueError("修改不能改变原单合约、客户号、方向或期限")
            ticket = int(previous["order_id"])
            reference = previous["order_ref"]
            if (
                not reference
                or request.original_client_id
                and request.original_client_id != reference
            ):
                raise ValueError("原单缺少稳定订单引用")
        else:
            self.api.orderid += 1
            ticket = self.api.orderid
        order = build_ibkr_order(request, self.api.account, ticket, self.api.clientid)
        order.orderRef = reference
        identity = dict(
            client_id=order.clientId,
            order_id=ticket,
            order_ref=reference,
            con_id=con_id,
            side=request.side,
            order_type=order.orderType,
            total_quantity=str(request.quantity),
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            outside_regular_hours=order.outsideRth,
            time_in_force=order.tif,
        )
        return PreparedOrder(request.client_order_id, identity, contract, order)

    def send_prepared(self, command: PreparedOrder) -> dict[str, Any]:
        """在调用网络之前保存完整客户身份，未知结果不能在同一会话重发。"""
        if not self.api.client.isConnected():
            raise RuntimeError("IBKR 执行会话已经断开")
        if command.intent_id in self.bindings:
            raise ValueError("IBKR 客户订单已发送，需核对券商结果")
        row = command.identity
        self.api.register_submission(row["order_id"], row["order_ref"])
        self.bindings[command.intent_id] = dict(row)
        from qrs.brokers.accounts.read_timing import measure_read
        from qrs.brokers.risk.stop import cross_boundary

        with measure_read("native_write"):
            cross_boundary()
            binding = self.bindings[command.intent_id]
            binding["client_called_ns"] = time.monotonic_ns()
            self.api.client.placeOrder(row["order_id"], command.contract, command.order)
            binding["client_returned_ns"] = time.monotonic_ns()
        return dict(row)
