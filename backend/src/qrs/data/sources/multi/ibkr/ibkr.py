"""把 IBKR 官方历史回调接入来源快照，保留 WAP、成交笔数和合约证据。

首期只读 Paper 会话，每个交易日一块；使用已有连接身份与账户锁，
历史查询直接调用官方 EClient，绕开会丢失来源字段的 query_history 转换。
"""

from __future__ import annotations

import copy
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import exchange_calendars as xcals
import pandas as pd
from ibapi.contract import Contract
from vnpy.event import EventEngine

from qrs.brokers.accounts.environment import TradingEnvironment
from qrs.brokers.adapters.ibkr.broker import (
    ReadOnlyGateway,
    contract_record,
    finite,
)
from qrs.brokers.adapters.ibkr.ibkr import connection_config
from qrs.brokers.adapters.ibkr.market import MarketApi
from qrs.brokers.adapters.ibkr.persistence import account_directory, account_lock
from qrs.config import Settings
from qrs.data.sources.provider_contracts import (
    IbkrBarsQuery,
    IngestRequest,
    RequestChunk,
)
from qrs.data.transport.provider_transport import wait_for_slot


class HistoryApi(MarketApi):
    """复用已验收的只读连接，补充原始历史 Bar 与完成屏障。"""

    def __init__(self, gateway: Any, config: Any) -> None:
        """建立当前块的回报缓冲。"""
        super().__init__(gateway, config)
        self.bars: list[dict[str, Any]] = []
        self.history_end: dict[str, str] | None = None
        self.historical_window_is_old = False

    def historicalData(self, reqId: int, bar: Any) -> None:
        """逐条保留官方值，Decimal 以字符串保存，检查表再严格转换。"""
        if reqId != 9101:
            self.fail("收到未知历史请求回报")
            return
        with self.condition:
            self.bars.append(
                {
                    "date": bar.date,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": str(bar.volume),
                    "wap": str(bar.wap),
                    "bar_count": bar.barCount,
                }
            )

    def historicalDataEnd(self, reqId: int, start: str, end: str) -> None:
        """只在正确的结束回调到达后允许发布来源块。"""
        if reqId != 9101:
            self.fail("历史结束回调编号不符")
            return
        self.history_end = {"start": start, "end": end}
        self.mark("history")

    def error(
        self,
        reqId: int,
        errorTime: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None:
        """旧窗口保留 2188 通知，其余请求错误失败，完成屏障保持必需。"""
        super().error(reqId, errorTime, errorCode, errorString, advancedOrderRejectJson)
        if errorCode == 2188 and reqId == 9101 and self.historical_window_is_old:
            self.service_notifications.append(
                {
                    "code": errorCode,
                    "request": reqId,
                }
            )
            return
        if reqId >= 0:
            message = errorString.replace(self.account, "[ACCOUNT]")
            self.fail(f"IBKR 历史请求失败 code={errorCode}, request={reqId}: {message}")


def history_parameters(
    chunk: RequestChunk,
) -> tuple[pd.Timestamp, pd.Timestamp, dict[str, Any]]:
    """统一实际请求与离线审计使用的 UTC 日期边界和固定行情口径。"""
    if chunk.end_exclusive != chunk.start + timedelta(days=1):
        raise ValueError("IBKR 首期每块必须为一个市场日期")
    start = pd.Timestamp(chunk.start).tz_localize("America/New_York").tz_convert("UTC")
    end = (
        pd.Timestamp(chunk.end_exclusive)
        .tz_localize("America/New_York")
        .tz_convert("UTC")
    )
    return (
        start,
        end,
        {
            "end_date_time": end.strftime("%Y%m%d-%H:%M:%S"),
            "duration": "1 D",
            "bar_size": "1 min",
            "what_to_show": "TRADES",
            "use_rth": True,
            "format_date": 2,
            "keep_up_to_date": False,
        },
    )


def fetch_history(
    settings: Settings, request: IngestRequest, chunk: RequestChunk
) -> dict[str, Any]:
    """确认证券身份后取得完整已结束交易日，超时取消当前请求并保留失败。"""
    query = request.query
    if not isinstance(query, IbkrBarsQuery):
        raise ValueError("要求 ibkr_bars 配方")
    mapping = next(
        item for item in query.mappings if item.source_symbol == chunk.subject
    )
    calendar = xcals.get_calendar("XNYS")
    if not calendar.is_session(str(chunk.start)):
        raise ValueError("IBKR 日块必须为已知美国交易日")
    if datetime.now(UTC) < calendar.session_close(str(chunk.start)).to_pydatetime():
        raise ValueError("只获取已完整结束的常规交易时段")
    config = connection_config(TradingEnvironment.PAPER)
    if not config.account.startswith("DU"):
        raise ValueError("首期历史验收只允许明确的 DU 模拟账户")
    config = config.model_copy(update={"client_id": config.client_id + 20})
    with account_lock(account_directory(config)):
        # 16 秒是保守工程节奏，避免紧邻重连和重复请求；不是一分钟 Bar 的官方硬限制。
        wait_for_slot(settings, "ibkr_history", 16.0)
        api = HistoryApi(ReadOnlyGateway(EventEngine(), "IB"), config)
        deadline = time.monotonic() + request.timeout_seconds
        started = datetime.now(UTC)
        start, end, params = history_parameters(chunk)
        api.historical_window_is_old = end <= started - timedelta(minutes=15)

        def receive() -> None:
            """将接收线程异常送回主线程，禁止无结束标记的部分成功。"""
            try:
                api.client.connect(config.host, config.port, config.client_id)
                api.client.run()
            except Exception as exc:
                api.fail(f"历史回调失败: {type(exc).__name__}")

        thread = threading.Thread(target=receive, daemon=True)
        requested = False
        try:
            thread.start()
            api.wait_for({"handshake", "identity"}, deadline)
            contract = Contract()
            contract.conId = mapping.ibkr_conid
            contract.exchange = mapping.ibkr_exchange
            api.client.reqContractDetails(9100, contract)
            api.wait_for({"contract:9100"}, deadline)
            matches = api.details.get(9100, [])
            if len(matches) != 1:
                raise ValueError("合约资料没有唯一结果")
            detail = matches[0]
            actual = detail.contract
            if (
                actual.conId != mapping.ibkr_conid
                or actual.symbol != mapping.source_symbol
                or actual.secType != "STK"
                or actual.currency != "USD"
                or actual.primaryExchange != mapping.ibkr_primary_exchange
            ):
                raise ValueError("IBKR 合约回报与冻结映射不一致")
            requested = True
            api.client.reqHistoricalData(
                9101,
                actual,
                params["end_date_time"],
                "1 D",
                "1 min",
                "TRADES",
                1,
                2,
                False,
                [],
            )
            api.wait_for({"history"}, deadline)
            return {
                "capture_level": "raw_ibapi_callbacks",
                "retrieved_at": datetime.now(UTC).isoformat(),
                "started_at": started.isoformat(),
                "elapsed_seconds": (datetime.now(UTC) - started).total_seconds(),
                "contract": contract_record(actual),
                "mapping": mapping.model_dump(mode="json"),
                "time_zone": detail.timeZoneId,
                "request": params,
                "requested_start_utc": start.isoformat(),
                "requested_end_utc": end.isoformat(),
                "completion": api.history_end,
                "records": copy.deepcopy(api.bars),
                "warnings": api.service_notifications,
                "request_notifications": copy.deepcopy(api.request_errors),
                "price_semantics": query.price_semantics,
            }
        finally:
            if requested and "history" not in api.ready and api.client.isConnected():
                api.client.cancelHistoricalData(9101)
            api.client.disconnect()
            thread.join(3)
            if thread.is_alive():
                raise RuntimeError("历史读取线程未退出")


def normalize_history(
    request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> pd.DataFrame:
    """从冻结回调重算检查表，保留整个原始响应并显式裁剪到请求市场日期。"""
    query = request.query
    if not isinstance(query, IbkrBarsQuery) or payload.get("completion") is None:
        raise ValueError("历史块缺少正确配方或结束证据")
    start, end, params = history_parameters(chunk)
    if (
        payload.get("capture_level") != "raw_ibapi_callbacks"
        or payload.get("request") != params
        or payload.get("requested_start_utc") != start.isoformat()
        or payload.get("requested_end_utc") != end.isoformat()
        or payload.get("price_semantics") != query.price_semantics
    ):
        raise ValueError("原始请求的时间或价格口径与冻结配方不一致")
    if not isinstance(payload["completion"], dict) or set(payload["completion"]) != {
        "start",
        "end",
    }:
        raise ValueError("历史结束证据不完整")
    retrieved = pd.Timestamp(payload["retrieved_at"])
    if retrieved.tz is None or retrieved < xcals.get_calendar("XNYS").session_close(
        str(chunk.start)
    ):
        raise ValueError("获取时刻必须在请求常规交易时段结束后且带时区")
    if any(item.get("code") == 2188 for item in payload.get("warnings", [])):
        started = pd.Timestamp(payload["started_at"])
        if (
            started.tz is None
            or started > retrieved
            or end > started - pd.Timedelta(minutes=15)
        ):
            raise ValueError("2188 通知只允许完整请求窗口早于开始获取至少 15 分钟")
    mapping = next(
        item for item in query.mappings if item.source_symbol == chunk.subject
    )
    if payload["mapping"] != mapping.model_dump(mode="json"):
        raise ValueError("来源块映射与配方不一致")
    contract = payload["contract"]
    if (
        contract["conId"] != mapping.ibkr_conid
        or contract["symbol"] != chunk.subject
        or contract["primaryExchange"] != mapping.ibkr_primary_exchange
        or contract["currency"] != "USD"
        or contract["exchange"] != "SMART"
        or contract["secType"] != "STK"
    ):
        raise ValueError("来源块合约身份不符")
    records = []
    for row in payload["records"]:
        if not str(row["date"]).isdigit():
            raise ValueError("formatDate=2 必须返回明确的 Unix 秒时间")
        bar_start = pd.Timestamp(int(row["date"]), unit="s", tz="UTC")
        records.append(
            {
                "source_symbol": chunk.subject,
                "instrument_id": mapping.instrument_id,
                "conid": contract["conId"],
                "bar_start": bar_start,
                **{
                    key: finite(row[key])
                    for key in ("open", "high", "low", "close", "volume")
                },
                "vwap": finite(row["wap"]),
                "transactions": finite(row["bar_count"]),
            }
        )
    columns = [
        "source_symbol",
        "instrument_id",
        "conid",
        "bar_start",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "vwap",
        "transactions",
    ]
    frame = pd.DataFrame(records, columns=columns)
    frame["bar_start"] = pd.to_datetime(frame["bar_start"], utc=True)
    frame["bar_end"] = frame["bar_start"] + pd.Timedelta(minutes=1)
    frame["session_date"] = frame["bar_start"].dt.tz_convert("America/New_York").dt.date
    # 服务可能在休市日期边界返回额外历史记录；原始响应完整保存，检查表明确使用半开区间。
    frame = frame[
        (frame["session_date"] >= chunk.start)
        & (frame["session_date"] < chunk.end_exclusive)
    ].copy()
    frame["currency"] = "USD"
    frame["exchange"] = contract["exchange"]
    frame["primary_exchange"] = contract["primaryExchange"]
    frame["mapping_revision"] = mapping.revision
    frame["interval"], frame["what_to_show"], frame["use_rth"] = "1m", "TRADES", True
    frame["price_semantics"] = query.price_semantics
    frame["retrieved_at"] = payload["retrieved_at"]
    frame["available_at"] = payload["retrieved_at"]
    from qrs.data.sources.providers import validate_chunk
    from qrs.data.sources.us.massive.massive import classify_sessions

    frame = classify_sessions(frame, "1m")
    if not (frame["session"] == "regular").all():
        raise ValueError("useRTH 请求返回了常规时段以外的 Bar")
    validate_chunk(request, chunk, frame)
    return frame
