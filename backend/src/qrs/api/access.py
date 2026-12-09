"""固定公开访问模式并验证网页控制入口，客户端声明只能收紧权限。

公开服务通过环境固定只读；账户控制额外要求入口持有共享秘密，操作者由服务端确定。
"""

import getpass
import os
import secrets
from pathlib import Path

from fastapi import HTTPException, Request


def public_readonly(request: Request) -> bool:
    """公开服务始终只读，受信代理也可以为单次请求收紧权限。"""
    return (
        os.environ.get("QRS_ACCESS_MODE", "workspace") == "public_readonly"
        or request.headers.get("x-quant-reader") == "public"
    )


def control_token(settings=None) -> str | None:
    """从显式环境或初始化工作区的私有文件读取入口凭据。"""
    token = os.environ.get("QRS_CONTROL_TOKEN")
    from qrs.config import get_settings

    workspace = (settings or get_settings()).workspace_root
    if token is None and workspace:
        path = Path(workspace).expanduser() / ".qrs/control-token"
        if path.is_file():
            if path.stat().st_mode & 0o077:
                raise ValueError("工作区控制凭据必须仅允许所有者访问")
            token = path.read_text().strip()
    if token is not None and len(token) < 32:
        raise ValueError("工作区控制凭据至少需要 32 个字符")
    return token


def readonly_guard(request: Request) -> None:
    """在路由执行之前拒绝公开入口的全部业务写入。"""
    if request.method not in {"GET", "HEAD", "OPTIONS"} and public_readonly(request):
        raise HTTPException(403, "公开只读入口禁止业务写入")


def control_operator(request: Request) -> str:
    """核验受信入口秘密，并以服务端账户留下审计身份。"""
    readonly_guard(request)
    expected = control_token(request.app.state.settings)
    supplied = request.headers.get("x-qrs-control-token", "")
    if expected is None or not secrets.compare_digest(expected, supplied):
        raise HTTPException(403, "账户控制需要受信工作区入口")
    return "web:" + os.environ.get("QRS_OPERATOR", getpass.getuser())
