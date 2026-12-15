"""通过官方 VN.py 连接逐项检查行情权限，保存合约、报价类型和请求错误。

诊断允许个别样本失败并明确报告，不将延迟行情或空报价标记为实时权限通过。
"""

from __future__ import annotations

import copy
import threading
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from ibapi.contract import Contract
from vnpy.event import EventEngine

from .broker import ReadOnlyGateway, SnapshotApi
from .ibkr import TradingEnvironment, connection_config, redact_broker_accounts
from .persistence import account_directory, account_lock, publish_json

SAMPLES = (
    ("AAPL", "STK", "SMART", "USD"),
    ("IBM", "STK", "SMART", "USD"),
    ("SPY", "STK", "SMART", "USD"),
    ("SPX", "IND", "CBOE", "USD"),
    ("EUR", "CASH", "IDEALPRO", "USD"),
)


class MarketApi(SnapshotApi):
    """以请求编号隔离合约和行情，连接错误仍采用账户读取的失败规则。"""

    def __init__(self, gateway: Any, config: Any) -> None:
        """初始化查询结果；对象仅供单次诊断连接使用。"""
        super().__init__(gateway, config)
        self.details: dict[int, list[Any]] = {}
        self.quotes: dict[int, dict[str, Any]] = {}
        self.requested_data_type: int | None = None
        self.request_errors: dict[int, list[dict[str, Any]]] = {}

    def error(
        self,
        reqId: int,
        errorTime: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None:
        """请求错误保留到所属样本，全局未知错误继续终止诊断。"""
        from .status import CONNECTION_LOST_CODES

        if (
            errorCode in CONNECTION_LOST_CODES
            or 718300 < reqId <= self.cash_summary_request
        ):
            super().error(
                reqId, errorTime, errorCode, errorString, advancedOrderRejectJson
            )
            return
        if reqId >= 0:
            with self.condition:
                self.request_errors.setdefault(reqId, []).append(
                    {
                        "code": errorCode,
                        "message": redact_broker_accounts(errorString, self.account),
                    }
                )
                self.condition.notify_all()
            return
        super().error(reqId, errorTime, errorCode, errorString, advancedOrderRejectJson)

    def contractDetails(self, reqId: int, details: Any) -> None:
        """保留原始合约资格、交易时间与价格规则。"""
        self.details.setdefault(reqId, []).append(details)

    def contractDetailsEnd(self, reqId: int) -> None:
        """合约查询必须收到自己的结束回调。"""
        self.mark(f"contract:{reqId}")

    def marketDataType(self, reqId: int, marketDataType: int) -> None:
        """保存券商确认的报价类型，不能只靠请求参数声称实时。"""
        with self.condition:
            if reqId not in self.quotes:
                return
            self.quotes[reqId]["data_type"] = marketDataType

    def tickPrice(self, reqId: int, tickType: int, price: float, attrib: Any) -> None:
        """保存价格及本机收到时间，不将其充当交易所成交时间。"""
        with self.condition:
            if reqId not in self.quotes:
                return
            self.quotes[reqId]["prices"][str(tickType)] = {
                "price": price,
                "received_at": datetime.now(UTC).isoformat(),
            }
            self.condition.notify_all()

    def tickSize(self, reqId: int, tickType: int, size: Any) -> None:
        """保存报价数量。"""
        with self.condition:
            if reqId not in self.quotes:
                return
            self.quotes[reqId]["sizes"][str(tickType)] = str(size)

    def tickString(self, reqId: int, tickType: int, value: str) -> None:
        """保存服务器最新成交时间等原始字段。"""
        with self.condition:
            if reqId not in self.quotes:
                return
            self.quotes[reqId]["strings"][str(tickType)] = value

    def tickReqParams(
        self, tickerId: int, minTick: float, bboExchange: str, snapshotPermissions: int
    ) -> None:
        """快照权限位只记录，不等同于已购买的订阅清单。"""
        with self.condition:
            if tickerId not in self.quotes:
                return
            self.quotes[tickerId]["snapshot_permissions"] = snapshotPermissions

    def subscribe(self, req_id: int, contract: Contract, data_type: int) -> None:
        """初始化缓冲后请求显式行情类型，禁止内部自动切换。"""
        self.quotes[req_id] = {"prices": {}, "sizes": {}, "strings": {}}
        if self.requested_data_type != data_type:
            self.client.reqMarketDataType(data_type)
            self.requested_data_type = data_type
        self.client.reqMktData(req_id, contract, "", False, False, [])


def quote_status(quote: dict[str, Any], errors: list[dict[str, Any]]) -> str:
    """按实际响应分类；存在错误或无正报价不能声称实时可用。"""
    if any(e["code"] != 10167 for e in errors) or (
        errors and quote.get("data_type") not in {3, 4}
    ):
        return "request_error"
    positive = any(0 < p["price"] < 1e100 for p in quote.get("prices", {}).values())
    if not positive:
        return "no_positive_price_observed"
    return {
        1: "realtime_observed",
        2: "frozen_observed",
        3: "delayed_observed",
        4: "delayed_frozen_observed",
    }.get(quote.get("data_type", 0), "unconfirmed_type")


def probe_market(
    mode: TradingEnvironment, data_type: int, seconds: float
) -> dict[str, Any]:
    """在账户互斥锁中检查五个代表性样本，归档所有结果并关闭订阅。"""
    if data_type not in {1, 2, 3, 4} or not 1 <= seconds <= 30:
        raise ValueError("行情类型必须为 1—4，观察时间必须为 1—30 秒")
    config = connection_config(mode)
    if (mode is TradingEnvironment.PAPER) != config.account.startswith("DU"):
        raise ValueError("环境与账户前缀不一致")
    directory = account_directory(config)
    with account_lock(directory):
        api = MarketApi(ReadOnlyGateway(EventEngine(), "IB"), config)
        report: dict[str, Any] = {
            "schema_version": "ibkr-market-probe-1.0",
            "state": "DISARMED",
            "environment": mode.value,
            "account_digest": config.account_digest,
            "started_at": datetime.now(UTC).isoformat(),
            "requested_type": data_type,
            "scope": "representative_samples_not_subscription_inventory",
            "samples": [],
        }

        def receive() -> None:
            """将连接与解码异常传回等待线程。"""
            try:
                api.client.connect(config.host, config.port, config.client_id)
                api.client.run()
            except Exception as exc:
                api.fail(f"行情接收失败: {type(exc).__name__}")

        thread = threading.Thread(target=receive, daemon=True)
        try:
            thread.start()
            api.wait_for({"handshake", "identity"}, time.monotonic() + 20)
            deadline = time.monotonic() + 20
            for req_id, fields in enumerate(SAMPLES, 8000):
                contract = Contract()
                (
                    contract.symbol,
                    contract.secType,
                    contract.exchange,
                    contract.currency,
                ) = fields
                api.client.reqContractDetails(req_id, contract)
            for req_id, fields in enumerate(SAMPLES, 8000):
                row: dict[str, Any] = {"symbol": fields[0], "request_id": req_id}
                try:
                    api.wait_for({f"contract:{req_id}"}, deadline)
                    details = api.details.get(req_id, [])
                    if len(details) != 1:
                        raise ValueError("合约查询没有唯一结果")
                    detail = details[0]
                    row.update(
                        con_id=detail.contract.conId,
                        min_tick=detail.minTick,
                        time_zone=detail.timeZoneId,
                        trading_hours=detail.tradingHours,
                        liquid_hours=detail.liquidHours,
                    )
                    api.subscribe(req_id, detail.contract, data_type)
                except (TimeoutError, ValueError) as exc:
                    row["contract_error"] = str(exc)
                report["samples"].append(row)
            with api.condition:
                api.condition.wait_for(lambda: api.failure is not None, timeout=seconds)
            api.wait_for(set(), time.monotonic())
            for row in report["samples"]:
                req_id = row["request_id"]
                with api.condition:
                    row["quote"] = copy.deepcopy(api.quotes.get(req_id, {}))
                    row["errors"] = copy.deepcopy(api.request_errors.get(req_id, []))
                if req_id in api.quotes and not any(
                    e["code"] != 10167 for e in row["errors"]
                ):
                    api.client.cancelMktData(req_id)
                row["status"] = (
                    "contract_failed"
                    if "contract_error" in row
                    else quote_status(row["quote"], row["errors"])
                )
            report.update(
                completed_at=datetime.now(UTC).isoformat(),
                service_notifications=api.service_notifications,
            )
            path = directory / "market_probes" / f"{uuid4().hex}.json"
            publish_json(path, report)
            return {"status": "diagnostic_complete", "report": str(path), **report}
        finally:
            api.client.disconnect()
            thread.join(3)
            if thread.is_alive():
                raise RuntimeError("行情接收线程未正常结束")
