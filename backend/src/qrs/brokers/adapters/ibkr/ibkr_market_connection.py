"""独立行情客户号的连接生命周期。重新握手、退避和通知均不涉及订单。"""

import queue
import time
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Event
from typing import Any

from .ibkr import IbkrConnectionConfig
from .ibkr_session import BrokerSession


def reject_order(*args: Any, **kwargs: Any) -> None:
    """在专用行情客户号的网络边界禁止下单、改单与撤单。"""
    raise RuntimeError("行情客户号禁止订单操作")


def run_market_connection(
    config: IbkrConnectionConfig,
    consume: Callable[[BrokerSession], None],
    notify: Callable[[str, dict], None],
    *,
    max_retries: int | None = None,
    stop: Event | None = None,
) -> None:
    """短暂传输故障在本进程重连；每代重新核验账户，配置与身份错误立即交付调用方。"""
    if max_retries is not None and max_retries < 0:
        raise ValueError("重试上限必须非负")
    failures = 0
    generation = 0
    outage_since = None
    while stop is None or not stop.is_set():
        generation += 1
        api = BrokerSession(config, queue.Queue(maxsize=10000))
        for name in ("placeOrder", "cancelOrder", "reqGlobalCancel"):
            setattr(api.client, name, reject_order)
        connected = None
        try:
            api.start()
            connected = time.monotonic()
            now = datetime.now(UTC)
            notify(
                "market_connection",
                {
                    "state": "connected",
                    "generation": generation,
                    "at": now.isoformat(),
                    "outage_seconds": (now - outage_since).total_seconds()
                    if outage_since
                    else 0,
                },
            )
            outage_since = None
            consume(api)
            return
        except (RuntimeError, OSError) as error:
            if not (
                api.transport_lost or isinstance(error, (ConnectionError, TimeoutError))
            ):
                raise
            if connected is not None and time.monotonic() - connected >= 60:
                failures = 0
            now = datetime.now(UTC)
            outage_since = outage_since or now
            wait = min(60, 2 ** min(failures, 6))
            notify(
                "market_connection",
                {
                    "state": "disconnected",
                    "generation": generation,
                    "reason": str(error),
                    "retry_in_seconds": wait,
                    "at": now.isoformat(),
                    "since": outage_since.isoformat(),
                    "outage_seconds": (now - outage_since).total_seconds(),
                },
            )
            if max_retries is not None and failures >= max_retries:
                raise
            failures += 1
        finally:
            api.close()
        if stop is None:
            time.sleep(wait)
        else:
            stop.wait(wait)
