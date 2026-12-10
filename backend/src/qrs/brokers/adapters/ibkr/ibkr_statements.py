"""以官方 Flex Web Service 或本地 XML 投递归档 活动报表。

凭据只从私有配置读取。获取受共享限流和有界轮询约束；所有响应留在私有目录，
活动报表须通过单账户及期间检查。模块只交付原始报表，不修改交易账本。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import stat
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests
from dotenv import dotenv_values

from qrs.config import get_settings
from qrs.io import ensure_private_directory as _private
from qrs.io import write_private_bytes as _write
from qrs.io import write_private_json as _json
from qrs.storage.locking import exclusive_lock

from .connection_profiles import PROFILE_PATTERN, ConnectionProfiles
from .statements.envelope import _xml, report_identity

FLEX_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
FLEX_HOSTS = {"ndcdyn.interactivebrokers.com", "gdcdyn.interactivebrokers.com"}
TRANSIENT_CODES = {1001, 1004, 1005, 1006, 1007, 1008, 1009, 1018, 1019, 1021}
FIELDS = (
    "QRS_IBKR_PAPER_FLEX_TOKEN",
    "QRS_IBKR_PAPER_FLEX_QUERY_ID",
    "QRS_IBKR_PAPER_FLEX_ACCOUNT_DIGEST",
)


ZONE = ZoneInfo("America/New_York")


def target_date(now: datetime) -> date:
    """美东05:15后取得前一工作日报表，账户利息日不依赖证券交易日历。"""
    if now.tzinfo is None:
        raise ValueError("同步时钟必须包含时区")
    day = (now.astimezone(ZONE) - timedelta(hours=5, minutes=15)).date() - timedelta(
        days=1
    )
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def next_release(now: datetime) -> str:
    """返回下一个会增加目标报告日的可用窗口，包含夏令时变化。"""
    local = now.astimezone(ZONE)
    for offset in range(9):
        candidate = datetime.combine(
            local.date() + timedelta(days=offset), clock_time(5, 15), ZONE
        )
        if candidate > now and target_date(candidate) > target_date(now):
            return candidate.astimezone(UTC).isoformat()
    raise ValueError("无法确定账户报表下次窗口")


@dataclass(frozen=True)
class FlexConfig:
    """保存只读报告凭据，repr 始终隐藏秘密。"""

    account_digest: str
    token: str = field(repr=False)
    query_id: str = field(repr=False)


def fields_for(environment: str) -> tuple[str, str, str]:
    """按已声明环境选择凭据字段，模拟与实盘使用同一解析流程。"""
    if environment not in {"paper", "live"}:
        raise ValueError("报表环境无效")
    prefix = f"QRS_IBKR_{environment.upper()}_FLEX_"
    return prefix + "TOKEN", prefix + "QUERY_ID", prefix + "ACCOUNT_DIGEST"


def config_path(
    environment: str = "paper",
    profile_id: str | None = None,
    account_digest: str | None = None,
) -> Path:
    """返回项目专用私有配置位置，不查找浏览器或其他账户凭据。"""
    fields_for(environment)
    root = get_settings().runtime_root / "ibkr"
    if profile_id is not None:
        if not re.fullmatch(PROFILE_PATTERN, profile_id) or len(profile_id) > 80:
            raise ValueError("Flex连接档案标识无效")
        candidate = root / "profiles" / profile_id / "reports.env"
        if candidate.exists():
            return candidate
    backend_env = get_settings().env_path
    fields = list(_profile_fields(profile_id)) if profile_id is not None else []
    expected = _bound_digest(environment, profile_id) if profile_id else account_digest
    if expected is not None:
        fields.extend(account_fields(expected))
    if fields and any(_settings(backend_env).get(key) for key in fields):
        return backend_env
    return root / f"{environment}-reports.env"


def _profile_fields(profile_id: str) -> tuple[str, str, str]:
    """集中环境文件使用档案专属字段，各账户的查询令牌独立绑定。"""
    if not re.fullmatch(PROFILE_PATTERN, profile_id) or len(profile_id) > 80:
        raise ValueError("Flex连接档案标识无效")
    prefix = "QRS_IBKR_PROFILE_" + re.sub(r"[.-]", "_", profile_id).upper() + "_FLEX_"
    return prefix + "TOKEN", prefix + "QUERY_ID", prefix + "ACCOUNT_DIGEST"


def account_fields(account_digest: str) -> tuple[str, str, str]:
    """没有交易连接档案的报表账户仍按唯一摘要隔离凭据。"""
    prefix = "QRS_IBKR_ACCOUNT_" + _digest(account_digest).upper() + "_FLEX_"
    return prefix + "TOKEN", prefix + "QUERY_ID", prefix + "ACCOUNT_DIGEST"


def _values(
    path: Path,
    environment: str,
    profile_id: str | None,
    account_digest: str | None = None,
) -> dict[str, str | None]:
    """账户专属字段存在时完整采用该组，缺项不向其他账户借用。"""
    values = _settings(path)
    candidates = [_profile_fields(profile_id)] if profile_id is not None else []
    if account_digest is not None:
        scoped = account_fields(account_digest)
        declared = values.get(scoped[0].removesuffix("TOKEN") + "ENVIRONMENT")
        if any(values.get(key) for key in scoped) and declared != environment:
            raise ValueError("Flex账户专属凭据环境与请求不同")
        candidates.append(scoped)
    for scoped in candidates:
        if any(values.get(key) for key in scoped):
            return dict(
                zip(
                    fields_for(environment),
                    (values.get(key) for key in scoped),
                    strict=True,
                )
            )
    return values


def _bound_digest(environment: str, profile_id: str | None) -> str | None:
    """从已登记档案读取预期账户，凭据不能改变调用方账户归属。"""
    if profile_id is None:
        return None
    profile = ConnectionProfiles().get(profile_id)
    if profile.environment.value != environment:
        raise ValueError("Flex连接档案环境与请求不符")
    return profile.account_digest


def _digest(value: str) -> str:
    """严格校验公开账户摘要，禁止把账户号码用作归档目录。"""
    if not re.fullmatch(r"[0-9a-f]{20}", value):
        raise ValueError("券商 报表账户摘要必须为20位小写十六进制")
    return value


def _settings(path: Path) -> dict[str, str | None]:
    """只读取显式私有配置；权限过宽直接失败。"""
    if not path.exists():
        return {}
    if not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ValueError("Flex 配置必须是仅当前用户可读写的普通文件（0600）")
    return dict(dotenv_values(path, interpolate=False))


def statement_status(
    path: Path | None = None,
    environment: str = "paper",
    profile_id: str | None = None,
    account_digest: str | None = None,
) -> dict[str, Any]:
    """仅报告字段是否配置；配置完整不等同于真实 券商 报表权限通过。"""
    fields = fields_for(environment)
    bound = _bound_digest(environment, profile_id)
    if (
        bound is not None
        and account_digest is not None
        and bound != _digest(account_digest)
    ):
        raise ValueError("Flex调用账户与连接档案不同")
    expected = bound or account_digest
    values = _values(
        path or config_path(environment, profile_id, expected),
        environment,
        profile_id,
        expected,
    )
    present = {key: bool(values.get(key)) for key in fields}
    if present[fields[2]]:
        digest = _digest(str(values[fields[2]]))
        if expected is not None and digest != expected:
            raise ValueError("Flex私有配置账户与连接档案不同")
    return {
        "status": "configured_unverified"
        if all(present.values())
        else "not_configured",
        "fields": present,
        "orders_enabled": False,
        "broker_permission_verified": False,
    }


def _config(
    path: Path | None,
    environment: str = "paper",
    profile_id: str | None = None,
    account_digest: str | None = None,
) -> FlexConfig:
    """完整校验令牌、查询号及预期账户，异常不含配置值。"""
    fields = fields_for(environment)
    bound = _bound_digest(environment, profile_id)
    if (
        bound is not None
        and account_digest is not None
        and bound != _digest(account_digest)
    ):
        raise ValueError("Flex调用账户与连接档案不同")
    expected = bound or account_digest
    values = _values(
        path or config_path(environment, profile_id, expected),
        environment,
        profile_id,
        expected,
    )
    if not all(values.get(key) for key in fields):
        raise ValueError("券商 Flex 尚未配置；请在私有配置文件中填写所需字段")
    token, query = str(values[fields[0]]), str(values[fields[1]])
    if not re.fullmatch(r"[0-9]+", token) or not re.fullmatch(r"[0-9]+", query):
        raise ValueError("Flex token 和 query ID 必须为数字；请在本机核对配置")
    digest = _digest(str(values[fields[2]]))
    if expected is not None and digest != expected:
        raise ValueError("Flex私有配置账户与连接档案不同，禁止发起请求")
    return FlexConfig(digest, token, query)


def _root(
    account_digest: str, archive_root: Path | None, environment: str = "paper"
) -> Path:
    """按 券商 账户摘要隔离响应与已验证报表。"""
    if environment not in {"paper", "live"}:
        raise ValueError("报表环境无效")
    root = (
        (archive_root or get_settings().storage_root / "trading_statements")
        / environment
        / _digest(account_digest)
    )
    _private(root)
    return root


def _archive(raw: bytes, digest: str, root: Path, origin: str) -> dict[str, Any]:
    """按原始字节摘要原子发布报表，同一内容重复投递保持原接收身份。"""
    identity = report_identity(raw, digest)
    sha = hashlib.sha256(raw).hexdigest()
    directory = root / "reports" / sha
    manifest = directory / "manifest.json"
    if manifest.exists():
        value = json.loads(manifest.read_text())
        if (
            (directory / "report.xml").read_bytes() != raw
            or value.get("sha256") != sha
            or any(value.get(key) != expected for key, expected in identity.items())
        ):
            raise ValueError("已归档报表内容或摘要被修改")
        return {
            **value,
            "xml_path": str((directory / "report.xml").resolve()),
            "reused": True,
        }
    _private(directory.parent)
    stage = Path(tempfile.mkdtemp(prefix=".pending-", dir=directory.parent))
    value = {
        **identity,
        "sha256": sha,
        "received_at": datetime.now(UTC).isoformat(),
        "origin": origin,
    }
    try:
        _write(stage / "report.xml", raw)
        _json(stage / "manifest.json", value)
        stage.rename(directory)
    finally:
        if stage.exists():
            for path in stage.iterdir():
                path.unlink()
            stage.rmdir()
    return {
        **value,
        "xml_path": str((directory / "report.xml").resolve()),
        "reused": False,
    }


def deliver_statement(
    xml_path: Path,
    account_digest: str,
    archive_root: Path | None = None,
    *,
    environment: str = "paper",
) -> dict[str, Any]:
    """接收本地官方原始 XML，校验并私有归档；不连接券商、不入账。"""
    root = _root(account_digest, archive_root, environment)
    with exclusive_lock(root / "archive.lock", wait=True):
        return _archive(xml_path.read_bytes(), account_digest, root, "local_delivery")


def _hide_flex_urls(record: logging.LogRecord) -> bool:
    """过滤 HTTP 库的 Flex URL 调试记录，避免查询参数中的令牌进入日志。"""
    return "FlexWebService" not in record.getMessage()


def retrieval_url(value: str) -> str:
    """仅接受官方两地下载端点，拒绝重定向、查询参数和任意返回地址。"""
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname in FLEX_HOSTS
            and parsed.port in {None, 443}
            and not parsed.username
            and not parsed.password
            and parsed.path == "/AccountManagement/FlexWebService/GetStatement"
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Flex下载地址不属于已核验的官方端点")
    return value


def _request(
    config: FlexConfig,
    endpoint: str,
    query: str,
    archive: Path,
    sequence: int,
    dates: tuple[date, date] | None = None,
    report_url: str | None = None,
    session: requests.Session | None = None,
) -> bytes:
    """只访问固定官方端点；逐令牌共享6.1秒间隔，完整归档响应而不记录URL。"""
    logging.getLogger("urllib3.connectionpool").addFilter(_hide_flex_urls)
    gate = (
        get_settings().storage_root
        / "trading_statements/.flex-rate"
        / hashlib.sha256(config.token.encode()).hexdigest()
    )
    _private(gate)
    with exclusive_lock(gate / "rate.lock", wait=True):
        state = gate / "last.json"
        now = time.time()
        previous = json.loads(state.read_text())["at"] if state.exists() else 0
        if now < previous:
            raise RuntimeError("系统时钟早于Flex共享限流记录，停止请求")
        delay = previous + 6.1 - now
        if delay > 0:
            time.sleep(delay)
        _json(state, {"at": time.time()})
        params = {"t": config.token, "q": query, "v": "3"}
        if dates is not None:
            params.update(
                fd=dates[0].strftime("%Y%m%d"), td=dates[1].strftime("%Y%m%d")
            )
        try:
            url = (
                retrieval_url(report_url)
                if report_url is not None
                else f"{FLEX_URL}/{endpoint}"
            )
            response = (session.get if session is not None else requests.get)(
                url,
                params=params,
                headers={"User-Agent": "Python/3.13 QRS-Flex/1.0"},
                timeout=(5, 20),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"IBKR Flex HTTP连接失败（{type(exc).__name__}）；请求凭据已从异常隐藏"
            ) from None
        raw = response.content
        _write(archive / f"{sequence:02d}-{endpoint}.xml", raw)
        _json(
            archive / f"{sequence:02d}-{endpoint}.json",
            {
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "received_at": datetime.now(UTC).isoformat(),
            },
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"IBKR Flex HTTP失败，状态码={response.status_code}；响应已私有归档"
            )
        return raw


def fetch_statement(
    start: date,
    end: date,
    path: Path | None = None,
    archive_root: Path | None = None,
    *,
    environment: str = "paper",
    max_requests: int = 12,
    refresh: bool = False,
    expected_account_digest: str | None = None,
    profile_id: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """按官方两阶段协议有界获取活动报表，重复成功请求默认复用已核验原文。"""
    if (
        not 1 <= max_requests <= 20
        or not start <= end < datetime.now(ZoneInfo("America/New_York")).date()
        or (end - start).days >= 365
    ):
        raise ValueError("Flex日期须为已结束日期且最多365天，请求次数为1至20")
    config = _config(path, environment, profile_id, expected_account_digest)
    if expected_account_digest is not None and config.account_digest != _digest(
        expected_account_digest
    ):
        raise ValueError("Flex私有配置账户与调用方绑定账户不同，禁止发起请求")
    root = _root(config.account_digest, archive_root, environment)
    request_key = hashlib.sha256(
        f"{config.account_digest}:{config.query_id}:{start}:{end}".encode()
    ).hexdigest()
    complete = root / "requests" / request_key / "complete.json"
    with exclusive_lock(root / "archive.lock", wait=True):
        if complete.exists() and not refresh:
            old = json.loads(complete.read_text())
            raw = Path(old["xml_path"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != old["sha256"]:
                raise ValueError("已完成Flex请求的原始报表被修改")
            return _archive(raw, config.account_digest, root, "flex_web_service")
        attempt = (
            root / "attempts" / f"{datetime.now(UTC):%Y%m%dT%H%M%S%f}-{uuid4().hex[:8]}"
        )
        _private(attempt)
        reference = None
        report_url = None
        for sequence in range(1, max_requests + 1):
            raw = _request(
                config,
                "SendRequest" if reference is None else "GetStatement",
                reference or config.query_id,
                attempt,
                sequence,
                (start, end) if reference is None else None,
                report_url=report_url,
                session=session,
            )
            reply = _xml(raw)
            if reply.tag == "FlexQueryResponse":
                identity = report_identity(raw, config.account_digest)
                if identity["fromDate"] != start.strftime("%Y%m%d") or identity[
                    "toDate"
                ] != end.strftime("%Y%m%d"):
                    raise ValueError("Flex实际报表期间与显式请求不一致")
                value = _archive(raw, config.account_digest, root, "flex_web_service")
                _json(complete, value)
                return value
            if reply.tag != "FlexStatementResponse":
                raise ValueError("Flex服务器返回未知XML响应；原文已私有归档")
            if reply.findtext("Status") == "Success" and reference is None:
                reference = reply.findtext("ReferenceCode", "")
                if not re.fullmatch(r"[0-9]+", reference):
                    raise ValueError("Flex成功响应缺少有效ReferenceCode")
                report_url = retrieval_url(
                    reply.findtext("Url") or reply.findtext("url") or ""
                )
                continue
            code = reply.findtext("ErrorCode", "")
            known_code = bool(re.fullmatch(r"[0-9]{4}", code))
            if not known_code or int(code) not in TRANSIENT_CODES:
                public_code = code if known_code else "unknown"
                raise RuntimeError(
                    f"IBKR Flex请求失败，code={public_code}；响应已私有归档"
                )
        raise TimeoutError("Flex有界轮询结束，报表仍未完整生成；响应已私有归档")
