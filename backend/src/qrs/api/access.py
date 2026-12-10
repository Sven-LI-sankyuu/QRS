"""按入口约束公开读者的访问权限。"""

import os

from fastapi import HTTPException, Request


def public_readonly(request: Request) -> bool:
    """公开服务始终只读，受信代理也可以为单次请求收紧权限。"""
    return (
        os.environ.get("QRS_ACCESS_MODE", "workspace") == "public_readonly"
        or request.headers.get("x-quant-reader") == "public"
    )


def readonly_guard(request: Request) -> None:
    """在路由执行之前拒绝公开入口的全部业务写入。"""
    if request.method not in {"GET", "HEAD", "OPTIONS"} and public_readonly(request):
        raise HTTPException(403, "公开只读入口禁止业务写入")
