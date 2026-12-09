"""经本机私有套接字请求受管服务动作，供 CLI 与已授权业务控制器复用。

本模块只传输明确的服务命令；服务选择、停单核验和进程组管理仍由唯一管家执行。
"""

import asyncio
import json
from pathlib import Path
from typing import Any


async def request_control(runtime: Path, request: dict[str, Any]) -> dict[str, Any]:
    """发送一条命令并完整读取响应，异常关闭连接且不自动重发未知动作。"""
    reader, writer = await asyncio.open_unix_connection(runtime / "ops.sock")
    try:
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        result = json.loads(await asyncio.wait_for(reader.readline(), 60))
        if not isinstance(result, dict):
            raise ValueError("进程管家返回无效结果")
        if not result.get("ok"):
            raise ValueError(result.get("error", "进程管家拒绝操作"))
        return result
    finally:
        writer.close()
        await writer.wait_closed()
