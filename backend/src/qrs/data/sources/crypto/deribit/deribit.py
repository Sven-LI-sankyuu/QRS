"""获取和读取 Deribit 官方当前 BTC 反向期权链。

公共 API 原始响应通过平台既有分块来源存储、发布和审计；转换表保留期权报价、
隐含波动率、对应远期及反向永续。当前快照仅供决策核验，不能提供历史可知期权链。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.instruments.options import ChainSnapshot, OptionQuote
from qrs.data.sources.provider_contracts import (
    DeribitChainQuery,
    IngestRequest,
    RequestChunk,
)
from qrs.data.transport.provider_transport import wait_for_slot
from qrs.io import read_json

API_ROOT = "https://www.deribit.com/api/v2/public/"


def fetch_chain(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
) -> dict[str, Any]:
    """抓取四个公共事实响应，不访问账户；每个请求保留时间及原始正文。"""
    query = request.query
    if not isinstance(query, DeribitChainQuery):
        raise TypeError("Deribit当前链需要专用查询")
    if query.capture_date != datetime.now(UTC).date():
        raise ValueError("capture_date必须为当前UTC日期；公共当前链不能回填历史")
    responses = []
    calls: list[tuple[str, dict[str, str | int]]] = [
        ("get_instruments", {"currency": "BTC", "kind": "option", "expired": "false"}),
        ("get_book_summary_by_currency", {"currency": "BTC", "kind": "option"}),
        ("get_instrument", {"instrument_name": "BTC-PERPETUAL"}),
        ("get_order_book", {"instrument_name": "BTC-PERPETUAL", "depth": 1}),
    ]
    from qrs.data.transport.transport_policy import build_http_session

    with build_http_session("deribit", settings) as session:
        for method, params in calls:
            wait_for_slot(settings, "deribit", 0.2)
            requested = datetime.now(UTC)
            response = session.get(
                API_ROOT + method, params=params, timeout=request.timeout_seconds
            )
            response.raise_for_status()
            received = datetime.now(UTC)
            body = response.json()
            if not isinstance(body, dict) or "error" in body or "result" not in body:
                raise ValueError(f"Deribit {method} 返回无效响应: {body}")
            responses.append(
                {
                    "method": method,
                    "params": params,
                    "body": body,
                    "requested_at": requested.isoformat(),
                    "received_at": received.isoformat(),
                }
            )
    if datetime.now(UTC).date() != query.capture_date:
        raise ValueError("获取跨越UTC日期边界，请按新日期重新获取")
    return {
        "capture_level": "raw_response",
        "responses": responses,
        "retrieved_at": responses[-1]["received_at"],
        "warnings": [
            "当前期权链为顺序公共请求快照，报价缺失保留为空；不声明历史研究资格"
        ],
    }


def normalize_chain(
    request: IngestRequest,
    chunk: RequestChunk,
    payload: dict[str, Any],
) -> pd.DataFrame:
    """由原始响应确定性转换完整链，拒绝身份、时间和合约规格冲突。"""
    query = request.query
    if not isinstance(query, DeribitChainQuery) or chunk.subject != "BTC":
        raise ValueError("来源块与BTC当前链请求不一致")
    responses = payload["responses"]
    expected = [
        "get_instruments",
        "get_book_summary_by_currency",
        "get_instrument",
        "get_order_book",
    ]
    if [x["method"] for x in responses] != expected:
        raise ValueError("当前链原始响应不完整或顺序冲突")
    for response in responses:
        start = datetime.fromisoformat(response["requested_at"])
        end = datetime.fromisoformat(response["received_at"])
        if start.tzinfo is None or end.tzinfo is None or start > end:
            raise ValueError("API获取时间非法")
        if (
            start.astimezone(UTC).date() != query.capture_date
            or end.astimezone(UTC).date() != query.capture_date
        ):
            raise ValueError("获取日期与请求日期不一致")
        if "error" in response["body"]:
            raise ValueError("原始响应包含API错误")
    available = datetime.fromisoformat(payload["retrieved_at"])
    if payload["retrieved_at"] != responses[-1]["received_at"]:
        raise ValueError("快照可用时间与最后响应不一致")
    instruments, summaries, hedge_contract, hedge_book = [
        x["body"]["result"] for x in responses
    ]
    names = [x["instrument_name"] for x in instruments]
    summary_names = [x["instrument_name"] for x in summaries]
    if (
        not instruments
        or len(set(names)) != len(names)
        or len(set(summary_names)) != len(summary_names)
    ):
        raise ValueError("期权合约或报价身份为空或重复")
    if set(names) != set(summary_names):
        raise ValueError("两次公共请求的期权目录不同，请重新获取完整当前链")
    if (
        hedge_contract["instrument_name"] != "BTC-PERPETUAL"
        or hedge_book["instrument_name"] != "BTC-PERPETUAL"
        or hedge_contract["instrument_type"] != "reversed"
        or hedge_contract["settlement_currency"] != "BTC"
    ):
        raise ValueError("对冲合约须为BTC结算的反向永续")
    summary_by_name = {x["instrument_name"]: x for x in summaries}
    quotes = []
    for instrument in sorted(instruments, key=lambda x: x["instrument_name"]):
        if (
            instrument["kind"] != "option"
            or instrument["instrument_type"] != "reversed"
            or instrument["contract_size"] != 1
            or instrument["quote_currency"] != "BTC"
            or instrument["settlement_currency"] != "BTC"
            or not instrument["is_active"]
        ):
            raise ValueError("期权须为活跃的一BTC名义、BTC报价及结算的反向合约")
        summary = summary_by_name[instrument["instrument_name"]]
        observed = datetime.fromtimestamp(summary["creation_timestamp"] / 1000, UTC)
        if (
            not datetime.fromisoformat(responses[1]["requested_at"])
            - timedelta(seconds=5)
            <= observed
            <= available
        ):
            raise ValueError("期权报价时间不在本次获取窗口附近")
        quote = OptionQuote(
            instrument_name=instrument["instrument_name"],
            option_type=instrument["option_type"],
            expiration=datetime.fromtimestamp(
                instrument["expiration_timestamp"] / 1000, UTC
            ),
            observed_at=observed,
            available_at=available,
            strike=instrument["strike"],
            forward_usd=summary["underlying_price"],
            mark_btc=summary["mark_price"],
            bid_btc=summary["bid_price"],
            ask_btc=summary["ask_price"],
            iv=None
            if summary["mark_iv"] is None or summary["mark_iv"] == 0
            else summary["mark_iv"] / 100,
            rate=summary["interest_rate"],
            quantity_step=instrument["min_trade_amount"],
        )
        quotes.append(quote)
    snapshot = ChainSnapshot(
        observed_at=datetime.fromtimestamp(hedge_book["timestamp"] / 1000, UTC),
        available_at=available,
        spot_usd=hedge_book["index_price"],
        hedge_mark_usd=hedge_book["mark_price"],
        hedge_bid_usd=hedge_book["best_bid_price"],
        hedge_ask_usd=hedge_book["best_ask_price"],
        hedge_step_usd=hedge_contract["min_trade_amount"],
        options=quotes,
    )
    shared = snapshot.model_dump(exclude={"options", "deliveries"})
    shared["hedge_observed_at"] = shared.pop("observed_at")
    shared["snapshot_available_at"] = shared.pop("available_at")
    return pd.DataFrame([{**x.model_dump(), **shared} for x in quotes])


def load_chain_snapshot(path: Path) -> tuple[ChainSnapshot, dict[str, Any]]:
    """只从平台已审计来源读取当前链，保留明确三元身份及manifest摘要。"""
    from qrs.data.pipelines.ingestion import iter_snapshot_frames

    manifest = read_json(path / "manifest.json")
    if (
        manifest["source_id"] != "deribit"
        or manifest["request"]["query"]["kind"] != "deribit_option_chain"
    ):
        raise ValueError("决策预览必须引用Deribit当前链来源版本")
    frame = pd.concat(list(iter_snapshot_frames(path)), ignore_index=True)
    shared_names = [
        "hedge_observed_at",
        "snapshot_available_at",
        "spot_usd",
        "hedge_mark_usd",
        "hedge_bid_usd",
        "hedge_ask_usd",
        "hedge_step_usd",
    ]
    if any(frame[x].nunique(dropna=False) != 1 for x in shared_names):
        raise ValueError("单点链内永续事实不一致")
    quotes = []
    for row in frame.to_dict(orient="records"):
        values = {x: row[x] for x in OptionQuote.model_fields}
        for name in ("iv", "bid_btc", "ask_btc"):
            if pd.isna(values[name]):
                values[name] = None
        quotes.append(OptionQuote.model_validate(values))
    first = frame.iloc[0]
    snapshot = ChainSnapshot(
        observed_at=first["hedge_observed_at"],
        available_at=first["snapshot_available_at"],
        options=quotes,
        **{x: first[x] for x in shared_names[2:]},
    )
    report = read_json(path / "quality_report.json")
    return snapshot, {
        x: report[x]
        for x in (
            "source_id",
            "dataset_id",
            "revision",
            "manifest_sha256",
            "research_ready",
        )
    }
