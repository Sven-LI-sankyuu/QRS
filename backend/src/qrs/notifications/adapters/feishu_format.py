"""统一飞书中文时间、数值和故障用语；原始诊断仅留在本机。"""

import re
from contextvars import ContextVar
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

DISPLAY_TIMEZONE = ContextVar("notification_display_timezone", default="Asia/Shanghai")


def beijing(value: str | datetime, reference: datetime | None = None) -> str:
    """北京时间精确到分钟，跨年显示年份。"""
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if parsed.tzinfo is None:
        raise ValueError("卡片时间缺少时区")
    parsed = parsed.astimezone(ZoneInfo(DISPLAY_TIMEZONE.get()))
    year = (
        (reference or datetime.now(UTC))
        .astimezone(ZoneInfo(DISPLAY_TIMEZONE.get()))
        .year
    )
    label = (
        "北京" if DISPLAY_TIMEZONE.get() == "Asia/Shanghai" else DISPLAY_TIMEZONE.get()
    )
    return (
        parsed.strftime("%m-%d %H:%M" if parsed.year == year else "%Y-%m-%d %H:%M")
        + " "
        + label
    )


def display(value, unit: str = "", signed: bool = False) -> str:
    """数字带千分位和可选正负号，文本中的完整时刻统一转换。"""
    if value is None:
        return "待核对"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        spec = "+,.2f" if signed else "," if isinstance(value, int) else ",.2f"
        text = format(value, spec)
    else:
        text = str(value)
    text = re.sub(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",
        lambda match: beijing(match.group()),
        text,
    )
    return (text + " " + unit).strip()


def fault_reason(raw: str, *, details_name: str = "部署详情") -> tuple[str, str]:
    """常见报错转为可行动原因；保护状态须由实际元数据单独证明。"""
    mappings = (
        (
            r"异常退出|退出码|进程退出",
            clean_text(raw)[:120],
            "请检查服务错误并核对后恢复",
        ),
        (
            r"observer_unavailable|尚无已发布观察|观察.*(?:不可用|失效)",
            clean_text(raw)[:120],
            "请检查部署运行进程与最近观察",
        ),
        (
            r"ConnectionRefusedError|连接被拒绝|端口.*拒绝",
            clean_text(raw)[:120],
            "请检查券商网关登录与连接端口",
        ),
        (
            r"校验|HISTORICAL_REVISION_CONFLICT|FEED_",
            clean_text(raw)[:120],
            "请核对数据来源与校验明细",
        ),
        (
            r"\b10197\b|No market data during competing(?: live)? session",
            "IBKR 实时行情被另一实盘会话占用",
            "请检查实盘与模拟账户的行情会话占用",
        ),
        ("IBKR API|code=502|连接已断开", "券商连接中断", "超过十五分钟请检查券商登录"),
        ("现金|对账超过同步宽限", "账户现金与账本有差额", "请核对流水与派息"),
        ("已冻结日线的开高低收发生修订", "历史日线发生修订", "请核实修订后再放行"),
        (
            "Yahoo HTTP 403|Yahoo Finance 返回 403|上游抓取失败",
            "外部行情暂缺",
            "请核查行情源",
        ),
    )
    for markers, reason, action in mappings:
        if re.search(markers, raw):
            return reason, action
    return clean_text(raw)[
        :120
    ] or "未记录具体错误原因", f"请打开{details_name}核查具体错误"


def clean_text(text: str) -> str:
    """堆栈仅保留最后一行异常原因，普通正文保留原有业务句子。"""
    if "Traceback (most recent call last):" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        text = lines[-1] if lines else ""
    return re.sub(r"\s+", " ", text).strip()


def visible(text: str) -> str:
    """主视图隐藏技术身份，原文只保存在本地事件。"""
    if re.search(
        r"(?i)traceback|(?:[A-Za-z]:\\|/[A-Za-z0-9_.-]+/)|https?://|(?:token|secret|key|password|authorization|account|参数|账户号|账号|凭据)\s*[:=]|\b(?:DU|U|F)\d{5,}\b|--[a-z]|\w+=[^\s]+",
        text,
    ):
        return "详细原因请在本机核对"
    text = clean_text(text).replace("证券", "标的").replace("股票", "标的")
    text = text.replace("observer_unavailable", "部署观察不可用")
    text = re.sub(r"\bdeployment_runtime_\w+\b", "部署运行服务", text)
    return re.sub(
        r"\b(?:[a-fA-F0-9]{16,64}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})\b",
        "（编号见明细）",
        display(text),
    )
