"""把数据采集与审计异常归为稳定错误码，原始详情由独立证据工件保留。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import unescape

import requests


@dataclass(frozen=True)
class DataFailure:
    """保存可公开的一行原因、机器错误码和是否允许自动重试。"""

    code: str
    summary: str
    retryable: bool


def classify_data_error(error: Exception | str) -> DataFailure:
    """按真实响应和异常类型分类，剥离 HTML；未知错误保持内部错误身份。"""
    text = str(error)
    lower = text.lower()
    if "FEED_MISSING_SESSIONS" in text:
        match = re.search(r"FEED_MISSING_SESSIONS[：:]([^\n]+)", text)
        reason = match.group(1).strip() if match else "日线缺少交易日"
        return DataFailure(
            "AUDIT_MISSING_SESSIONS", "日线日历校验未通过：" + reason, False
        )
    if "FEED_DEPENDENCY_NOT_READY" in text:
        return DataFailure("FEED_DEPENDENCY_NOT_READY", "盘前标准源依赖尚未更新", True)
    if "HISTORICAL_REVISION_CONFLICT" in text:
        return DataFailure(
            "HISTORICAL_REVISION_CONFLICT",
            "历史事实发生变化，已保存逐字段差异并停止合并",
            False,
        )
    if "下载授权" in text:
        return DataFailure("DOWNLOAD_AUTHORIZATION_INVALID", text, False)
    from qrs.data.sources.benchmark import BenchmarkUpstreamUnavailable
    from qrs.data.sources.multi.yahoo.daily import YahooPartialDailyError

    if isinstance(error, YahooPartialDailyError):
        return DataFailure(
            "UPSTREAM_QUOTES_NOT_READY",
            "Yahoo 目标日收盘字段尚未通过完整校验：" + text,
            True,
        )

    if "FEED_INVALID_PRICE" in text or "收盘数据无消费资格" in text:
        return DataFailure(
            "AUDIT_INVALID_QUOTES",
            "收盘行情校验未通过：" + text.removeprefix("FEED_INVALID_PRICE："),
            False,
        )
    if isinstance(error, (requests.Timeout, TimeoutError)):
        return DataFailure("UPSTREAM_TIMEOUT", "上游数据服务响应超时", True)
    if isinstance(error, requests.ConnectionError):
        return DataFailure("UPSTREAM_DISCONNECTED", "上游连接中断", True)
    if isinstance(error, requests.HTTPError) and error.response is not None:
        lower = f"http {error.response.status_code}"
    if re.search(r"\b401\b", lower) or any(
        word in lower for word in ("unauthorized", "credential", "api key")
    ):
        return DataFailure("AUTH_ERROR", "数据源认证失败，请核对授权配置", False)
    if isinstance(error, BenchmarkUpstreamUnavailable):
        return DataFailure(
            "UPSTREAM_QUOTES_NOT_READY", "上游收盘报价尚未就绪：" + text, True
        )
    if re.search(r"(?:http\s*|status(?:_code)?[=: ]+|code[=: ]+)(?:403)\b", lower):
        provider = "Yahoo Finance" if "yahoo" in lower else "上游数据服务"
        return DataFailure("UPSTREAM_HTTP_403", f"{provider} 返回 403 拒绝访问", False)
    if re.search(r"\b429\b", lower) or "rate limit" in lower or "限流" in text:
        return DataFailure("UPSTREAM_RATE_LIMIT", "上游数据服务限制请求频率", True)
    if "timed out" in lower:
        return DataFailure("UPSTREAM_TIMEOUT", "上游数据服务响应超时", True)
    if any(
        word in text for word in ("修订", "摘要不一致", "审计", "重叠", "历史数据改变")
    ):
        return DataFailure(
            "AUDIT_REVISION_MISMATCH", "数据版本或历史重叠审计未通过", False
        )
    if isinstance(error, (ValueError, KeyError, TypeError)) or "json" in lower:
        code, prefix = "PARSE_ERROR", "数据格式或配置校验失败"
    elif re.search(r"http\s*5\d\d", lower):
        return DataFailure("UPSTREAM_HTTP_5XX", "上游数据服务暂时不可用", True)
    else:
        code, prefix = "INTERNAL_ERROR", "数据任务执行失败"
    clean = re.split(r"<!doctype|<html", text, maxsplit=1, flags=re.I)[0]
    clean = unescape(re.sub(r"<[^>]*>", "", clean))
    clean = re.sub(r"^(?:[A-Za-z_][\w.]*)(?:Error|Exception):\s*", "", clean)
    if re.fullmatch(r"[A-Za-z_][\w.]*(?:Error|Exception)", clean.strip()):
        clean = "原始记录未保存具体原因"
    clean = re.sub(r"\s+", " ", clean).strip()[:180]
    return DataFailure(code, f"{prefix}：{clean}" if clean else prefix, False)
