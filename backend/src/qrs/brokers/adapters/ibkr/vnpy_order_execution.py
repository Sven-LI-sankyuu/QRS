"""把通用交易意图转换为官方 IBKR API 订单并保留稳定身份。

VN.py 提供连接与事件基础设施，订单字段在本模块显式构造，使 `orderRef`、整数数量、
订单时效和保护性止损不受官方适配器默认时间字符串及固定 DAY 行为限制。TWS API
明确拒绝碎股，本模块在调用券商前执行同一限制。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from decimal import Decimal
from typing import Any, Protocol

from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.order_cancel import OrderCancel

from qrs.brokers.orders.instructions import (
    TradingIntent,
    TradingIntentAction,
    TradingIntentSide,
    TradingOrderType,
)


def build_ibkr_order(
    intent: TradingIntent,
    account: str,
    order_id: int,
    client_id: int,
) -> Order:
    """把已经通过风险检查的意图完整转换为 IBKR Order。"""
    if intent.action is TradingIntentAction.CANCEL:
        raise ValueError("撤单意图不能转换为新 IBKR Order")
    if not account or order_id <= 0 or client_id <= 0:
        raise ValueError("IBKR 账户或订单身份无效")
    quantity = Decimal(str(intent.quantity))
    if quantity != quantity.to_integral_value():
        raise ValueError("IBKR TWS API 不支持碎股订单，数量必须为整数")
    order = Order()
    order.orderId = order_id
    order.clientId = client_id
    order.account = account
    order.action = "BUY" if intent.side is TradingIntentSide.BUY else "SELL"
    order.totalQuantity = quantity
    order.orderType = {
        TradingOrderType.MARKET: "MKT",
        TradingOrderType.LIMIT: "LMT",
        TradingOrderType.STOP: "STP LMT" if intent.limit_price is not None else "STP",
    }[intent.order_type]
    if intent.limit_price is not None:
        order.lmtPrice = intent.limit_price
    if intent.stop_price is not None:
        order.auxPrice = intent.stop_price
    order.tif = intent.time_in_force or (
        "GTC" if intent.purpose == "protective_stop" else "DAY"
    )
    order.outsideRth = intent.outside_regular_hours
    order.orderRef = intent.intent_id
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
    contract: Contract | None = None
    order: Order | None = None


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

    def restore(self, bindings: dict[str, dict[str, Any]]) -> None:
        """恢复经券商对账的订单绑定，禁止继承其他 API 客户号。"""
        for row in bindings.values():
            if row["client_id"] != self.api.clientid:
                raise ValueError("恢复订单的客户号与当前执行会话不一致")
        for row in bindings.values():
            self.api.register_submission(int(row["order_id"]), str(row["order_ref"]))
        self.bindings = {key: dict(value) for key, value in bindings.items()}
        self.api.orderid = max(
            [self.api.orderid, *(int(row["order_id"]) for row in bindings.values())]
        )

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

    def prepare(self, intent: TradingIntent) -> PreparedOrder:
        """验证条款并分配可持久化身份，全程不调用券商交易接口。"""
        original = None
        if intent.action is not TradingIntentAction.SUBMIT:
            original = self.bindings.get(str(intent.replaces_intent_id))
            if original is None:
                raise ValueError("修改或撤销引用尚未绑定的券商订单")
            if original["con_id"] != intent.con_id:
                raise ValueError("修改或撤销不能改变订单合约")
            if original["client_id"] != self.api.clientid:
                raise ValueError("禁止修改或撤销其他客户号的订单")
        if intent.action is TradingIntentAction.CANCEL:
            assert original is not None
            return PreparedOrder(intent.intent_id, {**original, "action": "cancel"})
        try:
            contract = self.contracts[intent.con_id]
        except KeyError as exc:
            raise KeyError(
                f"交易意图合约尚未完成 IBKR 资格查询: {intent.con_id}"
            ) from exc
        if original is not None:
            if original["side"] != intent.side.value:
                raise ValueError("修改不能改变订单方向")
            intent = intent.model_copy(
                update={"time_in_force": original["time_in_force"]}
            )
        for price in (intent.limit_price, intent.stop_price):
            if price is not None:
                self.validate_price(intent.con_id, price)
        if original is None:
            self.api.orderid += 1
        order_id = int(original["order_id"]) if original else self.api.orderid
        order = build_ibkr_order(
            intent,
            self.api.account,
            order_id,
            self.api.clientid,
        )
        if original and original["time_in_force"] == "GTD":
            order.tif = "GTD"
            order.goodTillDate = original["good_till_date"]
        elif (
            original is None
            and intent.purpose in {"entry", "exit"}
            and intent.time_in_force is None
        ):
            order.tif = "GTD"
            order.goodTillDate = intent.expires_at.astimezone(UTC).strftime(
                "%Y%m%d %H:%M:%S UTC"
            )
        root_ref = str(original["order_ref"]) if original else intent.intent_id
        order.orderRef = root_ref
        identity = {
            "client_id": order.clientId,
            "order_id": order.orderId,
            "order_ref": order.orderRef,
            "con_id": intent.con_id,
            "side": intent.side.value,
            "order_type": order.orderType,
            "total_quantity": float(order.totalQuantity),
            "limit_price": intent.limit_price,
            "stop_price": intent.stop_price,
            "outside_regular_hours": order.outsideRth,
            "time_in_force": order.tif,
            "good_till_date": order.goodTillDate,
        }
        return PreparedOrder(intent.intent_id, identity, contract, order)

    def send_prepared(self, command: PreparedOrder) -> dict[str, Any]:
        """仅发送已经持久化的命令，回调身份先于网络调用登记。"""
        if not self.api.client.isConnected():
            raise RuntimeError("IBKR 执行会话已经断开")
        identity = command.identity
        order_id = int(identity["order_id"])
        if command.order is None:
            self.api.client.cancelOrder(order_id, OrderCancel())
        else:
            self.api.register_submission(order_id, identity["order_ref"])
            self.api.client.placeOrder(order_id, command.contract, command.order)
            self.bindings[command.intent_id] = dict(identity)
        return dict(identity)

    def execute(self, intent: TradingIntent) -> dict[str, Any]:
        """兼容现有执行器入口，账户运行时在两步间持久化命令。"""
        return self.send_prepared(self.prepare(intent))
