"""本机和受信工作区的只读行情查询。跨域工作区关联在上层组合，响应禁止缓存内部诊断。"""

import logging
import traceback
from pathlib import Path
from typing import Annotated, Literal

import requests
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, FiniteFloat

from qrs.api.queries.terminal_research import WatchResearch, research
from qrs.data.query.indicators import compute_layers
from qrs.data.query.terminal import Busy, InvalidWindow, WatchEvent, WatchPage
from qrs.data.sources.watch_symbols import (
    QuoteProtocolError,
    WatchQuote,
    WatchSymbol,
    search,
    symbol,
)

router = APIRouter(prefix="/api/terminal")


def selection(key, interval=None):
    """拒绝来源之外的代码和周期。"""
    try:
        item = symbol(key)
    except ValueError:
        raise HTTPException(422, "symbol") from None
    if interval is not None and interval not in item.intervals:
        raise HTTPException(422, "interval")
    return item


async def safe(call):
    """仅公开可翻译的错误码，保留超时与限流的区别。"""
    try:
        return await call
    except InvalidWindow:
        raise HTTPException(422, "window") from None
    except Busy:
        raise HTTPException(429, "busy") from None
    except requests.Timeout:
        raise HTTPException(504, "timeout") from None
    except requests.HTTPError as exc:
        response = exc.response
        if response is not None and response.status_code == 429:
            delay = response.headers.get("Retry-After", "")
            headers = (
                {"Retry-After": delay} if delay.isdecimal() and len(delay) <= 6 else {}
            )
            raise HTTPException(429, "upstream_rate", headers=headers) from None
        refused = response is not None and response.status_code in (401, 403)
        raise HTTPException(502, "upstream_denied" if refused else "upstream") from None
    except QuoteProtocolError:
        raise HTTPException(502, "upstream_protocol") from None
    except requests.RequestException:
        raise HTTPException(502, "upstream_transport") from None
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        logging.getLogger("uvicorn.error").error(
            "terminal internal type=%s file=%s line=%d",
            type(exc).__name__,
            Path(frame.filename).name,
            frame.lineno,
        )
        raise HTTPException(500, "internal") from None


@router.get("/symbol")
def resolve_symbol(key: Annotated[str, Query(max_length=40)]) -> WatchSymbol:
    """按完整标识校验直达链接，无上游请求。"""
    return selection(key)


@router.get("/symbols")
def symbols(q: Annotated[str, Query(max_length=40)] = "") -> list[WatchSymbol]:
    """本机精确检索，不批量请求上游。"""
    return search(q)


@router.get("/history")
async def history(
    request: Request,
    key: str,
    interval: str,
    until: Annotated[int | None, Query(gt=0)] = None,
    days: Annotated[int, Query(ge=0, le=3653)] = 0,
    repair: bool = False,
    since: Annotated[int | None, Query(ge=0)] = None,
) -> WatchPage:
    """首次与补页都使用固定目标周期。"""
    item = selection(key, interval)
    return await safe(
        request.app.state.terminal.page(item, interval, until, days, repair, since)
    )


@router.get("/quotes")
async def quotes(
    request: Request, keys: Annotated[str, Query(max_length=500)]
) -> list[WatchQuote]:
    """只允许在同一供应商协议内批量读取。"""
    items = [selection(k) for k in keys.split(",")]
    if (
        len(items) > 16
        or len({i.provider for i in items}) > 1
        or (
            len(items) > 1
            and any(i.provider != "eastmoney" and i.product != "spot" for i in items)
        )
    ):
        raise HTTPException(422, "batch")
    return await safe(request.app.state.terminal.quotes(items))


@router.get(
    "/stream",
    responses={200: {"model": WatchEvent, "description": "每条 data 消息的结构"}},
)
async def stream(request: Request, key: str, interval: str):
    """由同源 HTTP 中间件核验身份，断开时异步生成器解除订阅。"""
    item = selection(key, interval)
    if item.provider != "binance" or item.basis != "trade":
        raise HTTPException(422, "stream")
    service = request.app.state.terminal
    if len(service.streams) >= 12 and (key, interval) not in service.streams:
        raise HTTPException(429, "busy")
    return StreamingResponse(
        service.subscribe(item, interval),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


class Layer(BaseModel):
    """单个有界技术指标。"""

    kind: Literal["MA", "EMA", "BOLL", "RSI", "MACD", "VOL"]
    period: int = Field(ge=2, le=500)


class LayerInput(BaseModel):
    """固定输入批次。仅接受计算需要的开盘时刻、收盘价、量与分段标志。"""

    rows: list[tuple[int, FiniteFloat, FiniteFloat | None, bool]] = Field(
        min_length=1, max_length=20000
    )
    layers: list[Layer] = Field(min_length=1, max_length=8)
    offset: int = Field(ge=0)
    prefix_gaps: int = Field(default=0, ge=0, le=20000)
    prefix_missing_volume: bool = False


class WatchLine(BaseModel):
    """与主图时间轴逐点对齐，省略重复时间戳。"""

    key: str
    values: list[float | None]


class WatchLayer(Layer):
    """各图层状态独立。"""

    state: Literal["ready", "warming", "missing", "error", "gaps"]
    lines: list[WatchLine]


@router.post("/indicators")
def indicators(batch: LayerInput) -> list[WatchLayer]:
    """无副作用批量计算，不查行情、不读取或执行工作区代码。"""
    try:
        return compute_layers(
            batch.rows,
            batch.layers,
            batch.offset,
            prefix_gaps=batch.prefix_gaps,
            prefix_missing_volume=batch.prefix_missing_volume,
        )
    except ValueError:
        raise HTTPException(422, "invalid") from None


@router.get("/research")
def workspace(
    request: Request, key: str, interval: str, start: int, end: int
) -> WatchResearch:
    """只核对给定窗口内已有事实。"""
    if not 0 < start < end < 4102444800:
        raise HTTPException(422, "window")
    return research(
        request.app.state.terminal_query, selection(key, interval), interval, start, end
    )
