"""按入口约束公开读者的访问权限。"""

import os

from fastapi import HTTPException, Request


def full_workspace_reader() -> bool:
    """仅允许受管的双入口服务显式选择完整工作区，独立公开服务保留发布范围。"""
    scope = os.environ.get("QRS_PUBLIC_SCOPE", "published")
    if scope == "published":
        return False
    if scope != "workspace":
        raise ValueError("QRS_PUBLIC_SCOPE 只允许 published 或 workspace")
    if os.environ.get("QRS_ACCESS_MODE", "workspace") != "workspace" or os.environ.get(
        "QRS_PUBLIC_WORKSPACE"
    ):
        raise ValueError("完整只读访问不能与独立公开服务或指定的展示工作区同时启用")
    return True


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
