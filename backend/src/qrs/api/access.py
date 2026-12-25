"""按入口约束公开读者的访问权限。"""

import logging
import os
from contextvars import ContextVar
from time import monotonic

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


def public_query_allowed(request: Request) -> bool:
    """工作区指标只计算请求体内的数值，其他公开查询不接受 POST。"""
    return request.method in {"GET", "HEAD", "OPTIONS"} or (
        request.method == "POST"
        and request.url.path == "/api/terminal/indicators"
        and request.app.state.full_workspace
    )


async def readonly_guard(request: Request) -> None:
    """在路由执行之前拒绝公开入口的全部业务写入。"""
    if public_readonly(request) and not public_query_allowed(request):
        raise HTTPException(403, "公开只读入口禁止业务写入")


_request_info = ContextVar("request_info", default=None)


def redact_access(record: logging.LogRecord) -> bool:
    """保留 Uvicorn 的五个格式参数，仅记录路由模板，不记录来访地址和原始网址。"""
    if not isinstance(record.args, tuple) or len(record.args) != 5:
        return True
    _, method, _, protocol, status = record.args
    info = _request_info.get()
    route, origin = "other", "api"
    if info:
        scope, start, version = info
        route = getattr(scope.get("route"), "path", "other")
        elapsed = round((monotonic() - start) * 1000)
        origin = f"at={record.created:.3f} version={version} elapsed_ms={elapsed}"
    record.args = (origin, method, route, protocol, status)
    return True


def track_access(request: Request, version: str) -> None:
    """请求任务独立计时，响应开始时框架已将匹配的路由模板写入请求范围。"""
    _request_info.set((request.scope, monotonic(), version))
