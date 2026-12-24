"""在可终止子进程内运行 OpenBB 的同步 Yahoo 获取器。

标准输入仅接收公开查询参数；依次获取拆股口径和分红复权口径，输出完整标准化
记录与警告。父进程限定两次调用的总时长，避免同步网络库绕过异步超时。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import warnings
from typing import Any


async def fetch_pair(params: dict[str, Any]) -> dict[str, Any]:
    """保留同一请求的两种口径，交由父进程校验日期与复权关系。"""
    import yfinance as yf
    from openbb_yfinance.models.equity_historical import (
        YFinanceEquityHistoricalFetcher,
    )

    from qrs.data.transport.download_transport import (
        AuthorizedDownloadSession,
        download_session,
    )

    payload: dict[str, Any] = {"capture_level": "provider_normalized"}
    with (
        download_session() as transport,
        warnings.catch_warnings(record=True) as caught,
    ):
        if isinstance(transport, AuthorizedDownloadSession):
            # OpenBB 在本独立 Yahoo 子进程内创建自己的 HTTP 会话。
            yf.config.network.proxy = transport.proxies["https"]
        warnings.simplefilter("always")
        for key, adjustment in (
            ("records", "splits_only"),
            ("adjusted_records", "splits_and_dividends"),
        ):
            result = await YFinanceEquityHistoricalFetcher.fetch_data(
                {**params, "adjustment": adjustment}, {}
            )
            rows = result.result if hasattr(result, "result") else result
            if not isinstance(rows, list) or not rows:
                raise ValueError("OpenBB 返回空日线或未支持的记录类型")
            payload[key] = [row.model_dump(mode="json") for row in rows]
    payload["warnings"] = [str(item.message) for item in caught]
    return payload


def main() -> None:
    """隔离供应商日志，保证标准输出只有一份 JSON。"""
    params = json.load(sys.stdin)
    with contextlib.redirect_stdout(sys.stderr):
        result = asyncio.run(fetch_pair(params))
    json.dump(result, sys.stdout, allow_nan=False)


if __name__ == "__main__":
    main()
