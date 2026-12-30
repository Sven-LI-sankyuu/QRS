"""经本机私有套接字请求受管服务动作，供 CLI 与已授权业务控制器复用。

本模块只传输明确的服务命令；服务选择、停单核验和进程组管理仍由唯一管家执行。
"""

import asyncio
import json
import os
import socket
import struct
from pathlib import Path
from typing import Any


async def request_control(runtime: Path, request: dict[str, Any]) -> dict[str, Any]:
    """发送一条命令并完整读取响应，异常关闭连接且不自动重发未知动作。"""
    reader, writer = await asyncio.open_unix_connection(runtime / "ops.sock")
    try:
        if request["action"] in {"ping", "recover"} and hasattr(socket, "SO_PEERCRED"):
            peer = writer.get_extra_info("socket").getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            pid, uid, _ = struct.unpack("3i", peer)
            if uid != os.getuid():
                raise ValueError("管家控制口归属不符")
            if request["action"] == "recover":
                from .query import process_identity

                if (
                    not request.get("instance")
                    or process_identity(pid) != request["instance"]
                ):
                    raise ValueError("接管前管家已变化")
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        result = json.loads(await asyncio.wait_for(reader.readline(), 60))
        if not isinstance(result, dict):
            raise ValueError("进程管家返回无效结果")
        if not result.get("ok"):
            raise ValueError(result.get("error", "进程管家拒绝操作"))
        if request["action"] == "ping" and hasattr(socket, "SO_PEERCRED"):
            if result.get("pid", pid) != pid:
                raise ValueError("管家应答与套接字归属不符")
        return result
    finally:
        writer.close()
        await writer.wait_closed()
