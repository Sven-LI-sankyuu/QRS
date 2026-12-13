"""验证引擎无关的外部回测包。

先冻结目录与摘要，再核对逐笔事实及可选日终账。模块可通过函数导入，
也可独立运行。校验错误和证据缺口分别返回，校验过程只读取文件。
"""

import argparse
import csv
import json
import re
import stat
import sys
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import Any, NoReturn

import pandas as pd
import pyarrow.parquet as pq

META = "bundle_meta.json"
TRADES = "trades.parquet"
OPEN_LOTS = "open_lots.parquet"
EQUITY = "daily_equity.parquet"
POSITIONS = "daily_positions.parquet"
REFERENCE = "reference_prices.parquet"
EVENTS = "cash_events.parquet"
WEIGHTS = "weights.parquet"
ORDERS = "orders.parquet"
CORE_META = {
    "schema_version",
    "engine_id",
    "strategy_id",
    "parameters",
    "market",
    "symbol",
    "timeframe",
    "requested_start",
    "requested_end",
    "actual_start",
    "actual_end",
    "initial_capital",
    "currency",
    "currency_decimals",
    "cost_model",
    "native_run_id",
    "native_metrics",
    "time_basis",
    "coverage_status",
    "termination_reason",
    "model_sha256",
    "performance",
    "terminal_boundary",
    "dataset_id",
    "symbols",
    "universe",
}
RESEARCH_META = {"hypothesis", "description"}
OBSERVATION_META = {
    "expected_sessions",
    "evidence_tier",
    "raw_files",
    "table_files",
    "capabilities",
}
SCHEMAS = {
    OPEN_LOTS: {
        "trade_id",
        "symbol",
        "side",
        "entry_time",
        "entry_session",
        "quantity",
        "entry_price",
        "commission",
        "entry_cash_pnl",
    },
    WEIGHTS: {"session_date", "symbol", "weight"},
    ORDERS: {
        "order_id",
        "symbol",
        "submitted_at",
        "filled_at",
        "status",
        "quantity",
        "filled_quantity",
    },
    TRADES: {
        "trade_id",
        "symbol",
        "entry_time",
        "exit_time",
        "side",
        "quantity",
        "entry_price",
        "exit_price",
        "gross_pnl",
        "net_pnl",
        "commission",
        "fees",
        "financing",
        "slippage",
        "other_cash_adjustment",
        "unknown_cost_reasons",
        "exit_reason",
        "entry_session",
        "exit_session",
        "entry_cash_pnl",
    },
    EQUITY: {"session_date", "as_of", "cash", "equity", "unrealized_pnl"},
    POSITIONS: {"session_date", "trade_id", "quantity", "marked_pnl"},
    REFERENCE: {"session_date", "as_of", "symbol", "close"},
    EVENTS: {"event_id", "event_time", "session_date", "trade_id", "kind", "amount"},
}
COSTS = {"commission", "fees", "financing", "slippage"}
OPTIONAL_NATIVE = {"sharpe_ratio", "max_drawdown_percent"}
LIQUIDATIONS = {"margin_stop_out", "stop_out", "forced_liquidation", "liquidation"}
RAW_SUFFIXES = {".json", ".csv", ".tsv", ".txt", ".log", ".html", ".htm", ".xml"}
PATH_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*\Z")
SECURITY_KEY = re.compile(
    r"(?:password|passwd|pwd|passphrase|token|apikey|apisecret|accesstoken|"
    r"refreshtoken|authorization|cookie|credentials?|privatekey|"
    r"account(?:id|login|number)|brokeraccount|login|investorpassword|"
    r"masterpassword|clientsecret|bearertoken|secret)"
)
SECRET_TEXT = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9_])["']?
    (?:password|passwd|pwd|passphrase|token|api[_ -]?(?:key|secret)|
       access[_ -]?token|refresh[_ -]?token|authorization|cookie|credentials?|
       private[_ -]?key|(?:broker[_ -]?)?account[_ -]?(?:id|number|login)|
       broker[_ -]?account|login|(?:investor|master)[_ -]?password|
       client[_ -]?secret|bearer[_ -]?token|secret)
    ["']?\s*[:=]\s*(?:"([^"]*)"|'([^']*)'|([^\s,;}\]]+))
    """
)
ABSOLUTE_TEXT = re.compile(
    r"(?i)(?<![A-Za-z0-9_:/])(?:[a-z]:[\\/]|\\\\[A-Za-z0-9_.-]+[\\/]|"
    r"/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|"
    r'/[a-z][a-z0-9_.-]*(?:/|(?=[\s"\']|$)))'
)
KEY_MATERIAL = re.compile(r"(?i)-----BEGIN [A-Z ]*(?:PRIVATE KEY|OPENSSH KEY)-----")
AUTH_MATERIAL = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[a-z0-9+/_=-]{8,}|\bhttps?://[^\s:@/]+:[^\s@/]+@"
)
FILE_URI = re.compile(r"(?i)\bfile://")
SAFE_NULL = {"", "null", "none", "redacted", "<redacted>", "[redacted]", "***"}
TS_TEXT = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?\Z"
)
DATE_TEXT = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
Bounds = tuple[str, pd.Timestamp, pd.Timestamp, int]
SessionSpan = dict[str, tuple[pd.Timestamp, pd.Timestamp]]


class BundleValidationError(ValueError):
    """表示冻结证据无效，code 用于机器识别拒绝原因。"""

    def __init__(self, code: str, message: str) -> None:
        """记录不含输入值的错误描述。"""
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class VerifiedBundle:
    """供本机导入器消费的标准表、证据摘要与非阻塞缺口。"""

    meta: dict[str, Any]
    trades: pd.DataFrame
    daily_equity: pd.DataFrame | None
    daily_positions: pd.DataFrame | None
    reference_prices: pd.DataFrame | None
    cash_events: pd.DataFrame | None
    content_digest: str
    core_digest: str
    warnings: list[dict[str, Any]]
    open_lots: pd.DataFrame | None = None
    weights: pd.DataFrame | None = None
    orders: pd.DataFrame | None = None
    capabilities: dict[str, bool] | None = None
    undefined_metrics: dict[str, str] | None = None


def fail(code: str, message: str) -> NoReturn:
    """立即拒绝错误，避免继续使用缺损证据。"""
    raise BundleValidationError(code, message)


def json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝重复字段，保留原始对象语义。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            fail("invalid_json", "JSON 对象含重复字段。")
        result[key] = value
    return result


def bad_constant(_: str) -> None:
    """拒绝 JSON 标准外的 NaN 和无穷值。"""
    fail("invalid_json", "JSON 含非有限数值。")


def parse_json(text: str) -> Any:
    """解析严格 JSON 并避免在错误中回显内容。"""
    try:
        return json.loads(
            text, object_pairs_hook=json_object, parse_constant=bad_constant
        )
    except BundleValidationError:
        raise
    except (ValueError, RecursionError):
        fail("invalid_json", "JSON 格式无法解析。")


def canonical_digest(value: Any) -> str:
    """对已校验的语义内容作确定性散列。"""
    raw = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(raw.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    """以有界内存读取文件，在 Python 3.10 及以上使用同一方法。"""
    digest = sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def secret_key(key: str) -> bool:
    """匹配认证字段的常见拼写，保留正常的观测与金额字段。"""
    return SECURITY_KEY.fullmatch(re.sub(r"[^A-Za-z0-9]", "", key).lower()) is not None


def redacted(value: Any) -> bool:
    """区分空值或明确遮盖文本与实际秘密。"""
    return value is None or (
        isinstance(value, str) and value.strip().lower() in SAFE_NULL
    )


def scan_text(value: str) -> None:
    """阻止常见密钥材料、认证赋值和本机绝对路径进入可移交证据。"""
    text = value.replace(r"\"", '"').replace(r"\\", "\\")
    if any(
        pattern.search(candidate)
        for candidate in (value, text)
        for pattern in (ABSOLUTE_TEXT, KEY_MATERIAL, AUTH_MATERIAL, FILE_URI)
    ):
        fail("sensitive_data", "包内含本机绝对路径或密钥材料。")
    for match in SECRET_TEXT.finditer(text):
        value = next((part for part in match.groups() if part is not None), "")
        if not redacted(value):
            fail("sensitive_data", "包内含未遮盖的认证字段。")


def scan_json(value: Any) -> None:
    """以结构和文本同时检查元数据，拒绝非有限数与认证字段。"""
    if isinstance(value, dict):
        for key, item in value.items():
            scan_text(key)
            if secret_key(key) and not redacted(item):
                fail("sensitive_data", "包内含未遮盖的认证字段。")
            scan_json(item)
    elif isinstance(value, list):
        for item in value:
            scan_json(item)
    elif isinstance(value, str):
        scan_text(value)
    elif isinstance(value, float) and not Decimal(str(value)).is_finite():
        fail("invalid_json", "JSON 含非有限数值。")


def text(value: Any, field: str) -> str:
    """验证普通文本字段并检查可能的认证或机器路径。"""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        fail("invalid_field", f"{field} 必须是非空文本。")
    scan_text(value)
    return value


def ident(value: Any, field: str) -> str:
    """验证可移交的稳定标识。"""
    result = text(value, field)
    if not IDENTIFIER.fullmatch(result):
        fail("invalid_field", f"{field} 的标识格式错误。")
    return result


def date_key(value: Any, field: str) -> str:
    """读取严格 ISO 日历日期，允许 Parquet 的 date 类型。"""
    if type(value) is date:
        return value.isoformat()
    if not isinstance(value, str) or not DATE_TEXT.fullmatch(value):
        fail("invalid_time", f"{field} 必须是完整 ISO 日期。")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        fail("invalid_time", f"{field} 日期无效。")


def timestamp(value: Any, clock: str, field: str) -> pd.Timestamp:
    """在明确声明的 UTC 或原生服务器钟面中解析时间。"""
    if not isinstance(value, (str, datetime)) or (
        isinstance(value, str) and not TS_TEXT.fullmatch(value)
    ):
        fail("invalid_time", f"{field} 必须包含日期和有效时分秒。")
    try:
        result = pd.Timestamp(value)
    except (ValueError, TypeError, OverflowError):
        fail("invalid_time", f"{field} 时间无效。")
    if pd.isna(result):
        fail("invalid_time", f"{field} 时间缺失。")
    if clock == "server_clock":
        if result.tzinfo is not None:
            fail("invalid_time", f"{field} 应使用不带偏移的原生服务器钟面。")
    else:
        offset = result.utcoffset()
        if offset is None or offset.total_seconds() != 0:
            fail("invalid_time", f"{field} 应使用带零偏移的 UTC 时间。")
    return result


def decimal(value: Any, field: str) -> Decimal:
    """接受有限的数值或十进制文本，不接受布尔和空值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        fail("invalid_number", f"{field} 必须是有限数。")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        fail("invalid_number", f"{field} 的十进制数无效。")
    if not result.is_finite():
        fail("invalid_number", f"{field} 必须是有限数。")
    return result


def money(value: Any, decimals: int, field: str) -> int:
    """按声明的币种最小记账单位转换，以整数严格对账。"""
    parsed = decimal(value, field)
    rep = parsed.as_tuple()
    scaled = Decimal((rep.sign, rep.digits, int(rep.exponent) + decimals))
    if scaled != scaled.to_integral_value() or scaled.copy_abs() >= 10**38:
        fail("money_precision", f"{field} 超出声明的货币记账精度或范围。")
    return int(scaled)


def optional_money(value: Any, decimals: int, field: str) -> int | None:
    """保留空的成本字段，不从空值推知成本。"""
    if not pd.api.types.is_scalar(value):
        fail("invalid_number", f"{field} 必须是有限数或空值。")
    return None if pd.isna(value) else money(value, decimals, field)


def positive(value: Any, field: str) -> Decimal:
    """数量和价格必须为正。"""
    out = decimal(value, field)
    if out <= 0:
        fail("invalid_number", f"{field} 必须为正。")
    return out


def raw_content(path: Path) -> None:
    """按可检查文本验证原件，特殊编码用显式 BOM 标识。"""
    if path.suffix.lower() not in RAW_SUFFIXES:
        fail("raw_format", "raw 原件必须是可核验的文本文件。")
    try:
        with path.open("rb") as stream:
            prefix = stream.read(4)
        encoding = (
            "utf-16" if prefix.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        )
        with path.open(encoding=encoding, newline="") as stream:
            if path.suffix.lower() == ".json":
                scan_json(parse_json(stream.read()))
                return
            tail = ""
            while chunk := stream.read(65536):
                if "\x00" in chunk:
                    fail("raw_format", "raw 原件含二进制或无编码标记的双字节文本。")
                scan_text(tail + chunk)
                tail = (tail + chunk)[-1024:]
            if path.suffix.lower() in {".csv", ".tsv"}:
                stream.seek(0)
                reader = csv.reader(
                    stream, delimiter="\t" if path.suffix.lower() == ".tsv" else ","
                )
                header = next(reader, [])
                guarded = [idx for idx, item in enumerate(header) if secret_key(item)]
                if guarded:
                    for record in reader:
                        if any(
                            idx < len(record) and not redacted(record[idx])
                            for idx in guarded
                        ):
                            fail("sensitive_data", "raw 表含未遮盖的认证列。")
    except (UnicodeError, OSError, csv.Error):
        fail("raw_format", "raw 原件无法作为 UTF-8 或有 BOM 的 UTF-16 文本读取。")


def portable(value: Any, raw: bool) -> str:
    """只接受标准目录中的可移交相对路径。"""
    if not isinstance(value, str):
        fail("unsafe_path", "原件或标准表路径无效。")
    parts = value.split("/")
    correct = (
        len(parts) == 2 and parts[0] == "raw"
        if raw
        else len(parts) == 1 and value in SCHEMAS
    )
    if not correct or any(not PATH_COMPONENT.fullmatch(part) for part in parts):
        fail("unsafe_path", "原件或标准表路径必须位于合同允许的相对目录。")
    return value


def checksums(
    meta: dict[str, Any], root: Path
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """核对精确目录、每个工件的大小与摘要，以及原始证据来源。"""
    expected = {META}
    seen = {META.casefold()}
    tables: dict[str, dict[str, Any]] = {}
    raw_records: list[dict[str, Any]] = []
    for key, raw in (("raw_files", True), ("table_files", False)):
        records = meta[key]
        if not isinstance(records, list) or not records:
            fail("manifest", f"{key} 必须含已冻结文件。")
        fields = (
            {"path", "bytes", "sha256", "role", "scope"}
            if raw
            else {"path", "bytes", "sha256"}
        )
        for record in records:
            if not isinstance(record, dict) or set(record) != fields:
                fail("manifest", f"{key} 文件记录字段不符。")
            name = portable(record["path"], raw)
            if name.casefold() in seen:
                fail("manifest", "文件清单含重复路径。")
            seen.add(name.casefold())
            expected.add(name)
            hashed = record["sha256"]
            count = record["bytes"]
            if (
                type(count) is not int
                or count <= 0
                or not isinstance(hashed, str)
                or not re.fullmatch(r"[0-9a-f]{64}", hashed)
            ):
                fail("manifest", "文件记录缺少有效字节数或安全散列。")
            if raw:
                ident(record["role"], "raw_files.role")
                if record["scope"] not in ("core", "observations"):
                    fail("manifest", "原件证据的 scope 无效。")
                raw_records.append(record)
            else:
                tables[name] = record
    if (
        not any(record["scope"] == "core" for record in raw_records)
        or TRADES not in tables
    ):
        fail("manifest", "必须提供核心原件与标准成交表。")
    observed = set()
    for child in root.rglob("*"):
        rel = child.relative_to(root).as_posix()
        mode = child.lstat().st_mode
        if stat.S_ISDIR(mode):
            if rel != "raw":
                fail("unsafe_path", "标准包含未声明目录。")
            continue
        if not stat.S_ISREG(mode):
            fail("unsafe_path", "标准包含符号链接或特殊文件。")
        observed.add(rel)
    if observed != expected:
        fail("manifest", "实际文件集合与清单不符。")
    for record in [*tables.values(), *raw_records]:
        child = root / record["path"]
        actual = file_sha256(child)
        if child.stat().st_size != record["bytes"] or actual != record["sha256"]:
            fail("digest_mismatch", "文件大小或安全散列不符。")
    for record in raw_records:
        raw_content(root / record["path"])
    return tables, raw_records


def symbols(meta: dict[str, Any]) -> list[str]:
    """将品种归一规则收口到组合合同校验器。"""
    from qrs.experiment.artifacts.canonical_checks import symbols as read_symbols

    return read_symbols(meta)


def meta_bounds(meta: dict[str, Any]) -> Bounds:
    """验证冻结身份、币种、时间界及两种覆盖状态。"""
    required = (
        CORE_META
        - {
            "termination_reason",
            "model_sha256",
            "performance",
            "terminal_boundary",
            "dataset_id",
            "symbols",
            "universe",
            "symbol",
        }
    ) | (OBSERVATION_META - {"expected_sessions", "capabilities"})
    if not required <= meta.keys() or set(meta) - (
        CORE_META | OBSERVATION_META | RESEARCH_META
    ):
        fail("meta_fields", "bundle_meta.json 的字段集合不符。")
    if meta["schema_version"] not in {"1.0", "1.1", "1.2"}:
        fail("schema_version", "不支持该外部回测包版本。")
    if "terminal_boundary" in meta and (
        meta["terminal_boundary"] != "previous_session_close"
        or meta["coverage_status"] != "complete"
        or meta["evidence_tier"] != "reconciled_daily_equity"
        or str(meta["engine_id"]).casefold() == "mt5"
    ):
        fail("coverage", "末柱结算须使用有完整日历的非 MT5 完整回测。")
    for field in ("engine_id", "strategy_id", "native_run_id"):
        ident(meta[field], field)
    symbols(meta)
    if meta["schema_version"] == "1.0" and (
        "symbol" not in meta or "symbols" in meta or "universe" in meta
    ):
        fail("symbols", "v1.0 须使用单 symbol。")
    for field in ("market", "timeframe"):
        text(meta[field], field)
    if "dataset_id" in meta:
        text(meta["dataset_id"], "dataset_id")
        if meta["engine_id"] == "mt5" and meta["dataset_id"] != meta["symbol"]:
            fail("meta_fields", "MT5 数据标识须为原生品种。")
    for field in RESEARCH_META:
        if meta.get(field) is not None:
            text(meta[field], field)
    model = meta.get("model_sha256")
    if model is not None and (
        not isinstance(model, str) or not re.fullmatch(r"[0-9a-f]{64}", model)
    ):
        fail("meta_fields", "model_sha256 必须是 64 位小写十六进制散列。")
    if "performance" in meta:
        performance = meta["performance"]
        if not isinstance(performance, dict) or set(performance) != {
            "periods_per_year",
            "annual_risk_free_rate",
        }:
            fail("performance", "performance 必须完整提供年化周期与无风险收益率。")
        count = performance["periods_per_year"]
        rate = performance["annual_risk_free_rate"]
        if type(count) is not int or count <= 0 or type(rate) not in (int, float):
            fail("performance", "年化周期须为正整数，无风险收益率须为有限数。")
        if decimal(rate, "performance.annual_risk_free_rate") <= -1:
            fail("performance", "年无风险收益率须大于 -1。")
    for field in ("parameters", "cost_model", "native_metrics"):
        if not isinstance(meta[field], dict) or (
            field == "cost_model" and not meta[field]
        ):
            fail("meta_fields", f"{field} 必须是 JSON 对象，成本模型须有内容。")
    if not isinstance(meta["currency"], str) or not re.fullmatch(
        r"[A-Z][A-Z0-9]{2,11}", meta["currency"]
    ):
        fail("currency", "账户币种代码无效。")
    n = meta["currency_decimals"]
    if type(n) is not int or not 0 <= n <= 18:
        fail("currency", "币种精度必须为 0 至 18 的整数。")
    if money(meta["initial_capital"], n, "initial_capital") <= 0:
        fail("invalid_number", "初始资金必须为正。")
    tier = meta["evidence_tier"]
    if tier not in ("trades_only", "reconciled_daily_equity"):
        fail("evidence_tier", "证据等级不支持。")
    clock = meta["time_basis"]
    if clock not in ("utc", "server_clock"):
        fail("invalid_time", "时钟类型不支持。")
    rs, re_, start, end = (
        timestamp(meta[field], clock, field)
        for field in ("requested_start", "requested_end", "actual_start", "actual_end")
    )
    if not rs < re_ or not rs <= start < end <= re_:
        fail("coverage", "请求窗口或实际覆盖边界无效。")
    reason = meta.get("termination_reason")
    state = meta["coverage_status"]
    if state == "complete":
        if (start, end) != (rs, re_) or reason is not None:
            fail("coverage", "完整覆盖必须保持请求边界并省略提前终止原因。")
    elif state == "early_stop":
        text(reason, "termination_reason")
        if start != rs or end >= re_:
            fail("coverage", "提前终止必须保留请求起点并缩短实际截止时间。")
    else:
        fail("coverage", "覆盖状态仅支持 complete 或 early_stop。")
    return clock, start, end, n


def read_table(path: Path, name: str) -> pd.DataFrame:
    """读标准 Parquet 并核对列集合，禁止额外文本载荷。"""
    try:
        schema = pq.read_schema(path)
        for metadata in (schema.metadata, *(field.metadata for field in schema)):
            for raw_key, raw_value in (metadata or {}).items():
                key, value = raw_key.decode("utf-8"), raw_value.decode("utf-8")
                scan_text(key)
                scan_text(value)
                if secret_key(key) and not redacted(value):
                    fail("sensitive_data", "标准表元数据含未遮盖的认证字段。")
        table = pd.read_parquet(path, engine="pyarrow")
    except BundleValidationError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError):
        fail("parquet", f"{name} 无法读取。")
    allowed = SCHEMAS[name] | (
        {"total_pnl", "commission", "slippage", "net_pnl"} if name == EQUITY else set()
    )
    if (
        not table.columns.is_unique
        or not SCHEMAS[name] <= set(table.columns)
        or set(table.columns) - allowed
    ):
        fail("table_columns", f"{name} 的标准列不符。")
    return table


def day_matches(day: str, moment: pd.Timestamp, field: str) -> None:
    """容纳跨午夜时钟与交易日不同，同时拒绝无关日期标签。"""
    if abs((moment.date() - date.fromisoformat(day)).days) > 1:
        fail("coverage", f"{field} 超出实际窗口。")


def in_window(
    value: pd.Timestamp,
    start: pd.Timestamp,
    end: pd.Timestamp,
    field: str,
    *,
    prior_close: bool = False,
) -> None:
    """交易按半开区间核对，允许明确属于前一日末柱的终端结算。"""
    if not (start <= value < end or (value == end and prior_close)):
        fail("coverage", f"{field} 超出实际窗口。")


def previous_session_close(meta: dict[str, Any], day: str, end: pd.Timestamp) -> bool:
    """要求归属最终交易日且恰为截止午夜前一个日历日。"""
    calendar = meta.get("expected_sessions")
    return (
        meta.get("terminal_boundary") == "previous_session_close"
        and end == end.normalize()
        and isinstance(calendar, list)
        and bool(calendar)
        and day == calendar[-1] == (end.date() - timedelta(days=1)).isoformat()
    )


def ordered(prev: Any, current: Any, field: str) -> None:
    """拒绝乱序或重复键。"""
    if prev is not None and prev >= current:
        fail("time_order", f"{field} 需要按合同主键严格排序。")


@dataclass(frozen=True)
class Trade:
    """已规范的闭仓分片，保留其实际时间、归属与账面金额。"""

    quantity: Decimal
    entry: pd.Timestamp
    exit: pd.Timestamp | None
    entry_day: str
    exit_day: str | None
    entry_cash: int
    net: int


def parse_trades(
    table: pd.DataFrame, meta: dict[str, Any], bounds: Bounds
) -> tuple[dict[str, Trade], set[str], int]:
    """校验每笔闭仓、金额恒等式、未知成本与时间顺序。"""
    clock, start, end, n = bounds
    output: dict[str, Trade] = {}
    unknown: set[str] = set()
    forced = 0
    previous = None
    for row in table.itertuples(index=False):
        key = ident(row.trade_id, "trade_id")
        symbol = text(row.symbol, "trades.symbol")
        side = ident(row.side, "trades.side")
        if (
            key in output
            or symbol not in symbols(meta)
            or side not in ("long", "short")
        ):
            fail("trade_identity", "成交编号重复，或品种、方向与单品种合同不符。")
        entry = timestamp(row.entry_time, clock, "entry_time")
        exit_ = timestamp(row.exit_time, clock, "exit_time")
        in_window(entry, start, end, "entry_time")
        entry_day = date_key(row.entry_session, "entry_session")
        exit_day = date_key(row.exit_session, "exit_session")
        in_window(
            exit_,
            start,
            end,
            "exit_time",
            prior_close=(
                exit_ == end
                and row.exit_reason == "end_of_test"
                and previous_session_close(meta, exit_day, end)
            ),
        )
        day_matches(entry_day, entry, "entry_session")
        day_matches(exit_day, exit_, "exit_session")
        if entry > exit_ or entry_day > exit_day:
            fail("trade_pair", "开仓时刻或归属交易日晚于平仓。")
        signature = (exit_, entry, key)
        ordered(previous, signature, TRADES)
        previous = signature
        units = positive(row.quantity, "quantity")
        positive(row.entry_price, "entry_price")
        reason = ident(row.exit_reason, "exit_reason")
        exit_price = decimal(row.exit_price, "exit_price")
        if exit_price < 0 or (exit_price == 0 and reason != "delisting"):
            fail("trade_price", "平仓价须为正；明确退市现金清算允许为零。")
        forced += reason in LIQUIDATIONS
        net = money(row.net_pnl, n, "net_pnl")
        gross = money(row.gross_pnl, n, "gross_pnl")
        adjustment = money(row.other_cash_adjustment, n, "other_cash_adjustment")
        on_entry = money(row.entry_cash_pnl, n, "entry_cash_pnl")
        cost = {col: optional_money(getattr(row, col), n, col) for col in COSTS}
        missing = {col for col, val in cost.items() if val is None}
        reasons = parse_json(text(row.unknown_cost_reasons, "unknown_cost_reasons"))
        expected_keys = missing | ({"other_cash_adjustment"} if adjustment else set())
        if not isinstance(reasons, dict) or set(reasons) != expected_keys:
            fail("unknown_cost", "成本空值或非零调整缺少逐项来源说明。")
        for value in reasons.values():
            text(value, "unknown_cost_reasons")
        unknown.update(missing)
        commission, fees = (cost[c] for c in ("commission", "fees"))
        if any(value is not None and value < 0 for value in (commission, fees)):
            fail("trade_amount", "佣金和费用必须使用非负支出金额。")
        cash_components = (
            -commission if commission is not None else 0,
            -fees if fees is not None else 0,
            cost["financing"],
        )
        if net != gross + adjustment + sum(
            value for value in cash_components if value is not None
        ):
            fail("trade_amount", "净盈亏与原生毛盈亏、已归因现金及单列调整不对平。")
        output[key] = Trade(units, entry, exit_, entry_day, exit_day, on_entry, net)
    return output, unknown, forced


def parse_open_lots(data, trades, meta, bounds):
    """仅接受完整日终层的现货多头余仓，按数量、入场费和独立标记价逐日核对。"""
    clock, start, end, n = bounds
    required = {EQUITY, POSITIONS, REFERENCE, EVENTS}
    if (
        not required <= data.keys()
        or any(data[key].empty for key in required | {OPEN_LOTS})
        or meta.get("market") != "spot"
        or meta["currency"] != "USDT"
        or meta["evidence_tier"] != "reconciled_daily_equity"
    ):
        fail("open_lots", "现货余仓缺少可核对的日结、持仓、现金或独立价格")
    model = meta["cost_model"]
    size = positive(model["contract_size"], "contract_size")
    rate = decimal(model["commission_rate"], "commission_rate")
    if size != 1 or rate < 0 or rate >= 1:
        fail("open_lots", "现货乘数或费率无效")
    quantum = Decimal(1).scaleb(-n)
    basis = {}
    for row in data[OPEN_LOTS].itertuples(index=False):
        key = ident(row.trade_id, "trade_id")
        if key in trades or row.symbol not in symbols(meta) or row.side != "long":
            fail("open_lots", "重复或未知现货余仓")
        entry = timestamp(row.entry_time, clock, "entry_time")
        in_window(entry, start, end, "entry_time")
        day = date_key(row.entry_session, "entry_session")
        day_matches(day, entry, "entry_session")
        quantity = positive(row.quantity, "quantity")
        price = positive(row.entry_price, "entry_price")
        fee = money(row.commission, n, "commission")
        cost = money(row.entry_cash_pnl, n, "entry_cash_pnl")
        if fee != -cost or fee != money(
            (price * quantity * size * rate).quantize(quantum), n, "commission"
        ):
            fail("open_lots", "现货余仓入场费用不符")
        trades[key] = Trade(quantity, entry, None, day, None, cost, cost)
        basis[key] = (row.symbol, price)
    prices = {
        (r.session_date, r.symbol): positive(r.close, "close")
        for r in data[REFERENCE].itertuples()
    }
    for row in data[POSITIONS].itertuples():
        if row.trade_id in basis:
            symbol, entry_price = basis[row.trade_id]
            close = prices.get((row.session_date, symbol))
            if close is None or (
                (close - entry_price) * trades[row.trade_id].quantity
            ).quantize(quantum) != decimal(row.marked_pnl, "marked_pnl"):
                fail("open_lots", "余仓逐日估值与参考价不符")


def day_cash(
    trades: dict[str, Trade], events: pd.DataFrame | None, bounds: Bounds
) -> tuple[dict[str, int], SessionSpan]:
    """按实际事件或开平两时点重建逐日已兑现现金。"""
    result: dict[str, int] = defaultdict(int)
    spans: SessionSpan = {}

    def add(day: str, moment: pd.Timestamp, value: int) -> None:
        """记录当日金额与第一笔、最后一笔的时刻。"""
        first, last = spans.get(day, (moment, moment))
        spans[day] = min(first, moment), max(last, moment)
        result[day] += value

    if events is None:
        for trade in trades.values():
            add(trade.entry_day, trade.entry, trade.entry_cash)
            if trade.exit is not None:
                add(trade.exit_day, trade.exit, trade.net - trade.entry_cash)
        return result, spans
    clock, start, end, n = bounds
    previous = None
    seen = set()
    totals: dict[str, int] = defaultdict(int)
    entries: dict[str, int] = defaultdict(int)
    for row in events.itertuples(index=False):
        key = ident(row.event_id, "event_id")
        who = ident(row.trade_id, "cash_events.trade_id")
        kind = ident(row.kind, "cash_events.kind")
        if kind in {"deposit", "withdrawal", "funding", "external_transfer"}:
            fail("cash_event", "标准包不接收外部资金流。")
        moment = timestamp(row.event_time, clock, "cash_events.event_time")
        day = date_key(row.session_date, "cash_events.session_date")
        day_matches(day, moment, "cash_events.session_date")
        ordered(previous, (moment, key), EVENTS)
        previous = (moment, key)
        if key in seen or who not in trades:
            fail("cash_event", "现金事件重复或无法关联闭仓分片。")
        seen.add(key)
        trade = trades[who]
        in_window(
            moment,
            start,
            end,
            "cash_events.event_time",
            prior_close=(
                kind != "entry" and (moment, day) == (trade.exit, trade.exit_day)
            ),
        )
        if (
            moment < trade.entry
            or day < trade.entry_day
            or (
                trade.exit is not None and (moment > trade.exit or day > trade.exit_day)
            )
            or (trade.exit is None and kind != "entry")
        ):
            fail("cash_event", "现金事件超出对应仓位的生命周期。")
        value = money(row.amount, n, "cash_events.amount")
        totals[who] += value
        if kind == "entry":
            if (moment, day) != (trade.entry, trade.entry_day):
                fail("cash_event", "entry 事件没有对到开仓时刻与归属交易日。")
            entries[who] += value
        add(day, moment, value)
    if any(
        totals[key] != trade.net or entries[key] != trade.entry_cash
        for key, trade in trades.items()
    ):
        fail("cash_event", "逐笔现金事件按闭仓分片汇总后不对平。")
    return result, spans


def sessions(meta: dict[str, Any]) -> list[str]:
    """验证独立声明的期望交易日历。"""
    raw = meta.get("expected_sessions", [])
    if not isinstance(raw, list):
        fail("session_coverage", "expected_sessions 必须是日期数组。")
    result: list[str] = []
    for value in raw:
        key = date_key(value, "expected_sessions")
        ordered(result[-1] if result else None, key, "expected_sessions")
        result.append(key)
    return result


def daily_ledger(
    table: pd.DataFrame,
    expected: list[str],
    trades: dict[str, Trade],
    cash: dict[str, int],
    spans: SessionSpan,
    meta: dict[str, Any],
    bounds: Bounds,
) -> dict[str, tuple[pd.Timestamp, int]]:
    """核对逐日现金、权益与可核验的全部实际日历。"""
    clock, start, end, n = bounds
    if not expected or table.empty:
        fail("session_coverage", "完整层必须提供独立期望交易日历和日终账。")
    days = [
        date_key(value, "daily_equity.session_date") for value in table["session_date"]
    ]
    if days != expected or set(cash) - set(expected):
        fail("session_coverage", "标准日终账或已兑现现金没有覆盖同一交易日历。")
    balance = money(meta["initial_capital"], n, "initial_capital")
    mark = {}
    previous = None
    previous_marks: dict[str, pd.Timestamp | None] = {}
    openings = sorted((trade.entry, trade.entry_day) for trade in trades.values())
    closings = sorted(
        (trade.exit, trade.exit_day)
        for trade in trades.values()
        if trade.exit is not None
    )
    for row, day in zip(table.itertuples(index=False), days, strict=True):
        as_of = timestamp(row.as_of, clock, "daily_equity.as_of")
        in_window(
            as_of,
            start,
            end,
            "daily_equity.as_of",
            prior_close=(as_of == end and previous_session_close(meta, day, end)),
        )
        day_matches(day, as_of, "daily_equity.session_date")
        ordered(previous, as_of, EQUITY)
        previous_marks[day] = previous
        if day in spans:
            earliest, latest = spans[day]
            if latest > as_of or (previous is not None and earliest < previous):
                fail("session_coverage", "现金事件在其归属日的观测边界之外。")
        previous = as_of
        balance += cash.get(day, 0)
        observed_cash = money(row.cash, n, "daily_equity.cash")
        unrealized = money(row.unrealized_pnl, n, "daily_equity.unrealized_pnl")
        equity = money(row.equity, n, "daily_equity.equity")
        if observed_cash != balance or equity != balance + unrealized:
            fail("daily_balance", "日终现金或权益与原生成交及浮动损益不对平。")
        if unrealized and bisect_right(openings, (as_of, day)) == bisect_right(
            closings, (as_of, day)
        ):
            fail("daily_balance", "空仓时仍有浮动损益。")
        mark[day] = (as_of, unrealized)
    for trade in trades.values():
        if trade.entry_day not in mark or (
            trade.exit is not None and trade.exit_day not in mark
        ):
            fail("session_coverage", "交易开平归属日缺少日终账。")
        for moment, day in (
            (trade.entry, trade.entry_day),
            (trade.exit, trade.exit_day),
        ):
            if moment is None:
                continue
            prior = previous_marks[day]
            if moment > mark[day][0] or (prior is not None and moment < prior):
                fail("session_coverage", "交易时刻在其归属日的观测边界之外。")
    if (
        len(closings) == len(trades)
        and mark[expected[-1]][1] != 0
        or (closings and closings[-1][0] > mark[expected[-1]][0])
    ):
        fail("terminal_balance", "最后日终须在完全结算后，浮动损益为零。")
    return mark


def match_positions(
    table: pd.DataFrame | None,
    trades: dict[str, Trade],
    marks: dict[str, tuple[pd.Timestamp, int]],
    bounds: Bounds,
) -> None:
    """从逐笔生命周期核对每个日终持仓的数量和浮盈亏。"""
    n = bounds[3]
    if table is None:
        return
    previous = None
    observed: dict[str, dict[str, Decimal]] = defaultdict(dict)
    floats: dict[str, int] = defaultdict(int)
    for row in table.itertuples(index=False):
        day = date_key(row.session_date, "daily_positions.session_date")
        key = ident(row.trade_id, "daily_positions.trade_id")
        ordered(previous, (day, key), POSITIONS)
        previous = (day, key)
        if day not in marks or key not in trades:
            fail("position", "日终持仓关联了未知日期或闭仓分片。")
        observed[day][key] = positive(row.quantity, "daily_positions.quantity")
        floats[day] += money(row.marked_pnl, n, "daily_positions.marked_pnl")
    openings = sorted(
        ((trade.entry, trade.entry_day), key) for key, trade in trades.items()
    )
    closings = sorted(
        ((trade.exit, trade.exit_day), key)
        for key, trade in trades.items()
        if trade.exit is not None
    )
    start = stop = 0
    active = {}
    for day, (as_of, net_mark) in marks.items():
        while start < len(openings) and openings[start][0] <= (as_of, day):
            key = openings[start][1]
            active[key] = trades[key].quantity
            start += 1
        while stop < len(closings) and closings[stop][0] <= (as_of, day):
            active.pop(closings[stop][1], None)
            stop += 1
        if active != observed.get(day, {}) or net_mark != floats.get(day, 0):
            fail("position", "日终仓位数量或浮动盈亏与逐笔生命周期不符。")


def reference(
    table: pd.DataFrame | None,
    meta: dict[str, Any],
    marks: dict[str, tuple[pd.Timestamp, int]],
    bounds: Bounds,
) -> None:
    """校验可选的同源标的收盘事实，保持日末时刻与账户一致。"""
    if table is None:
        return
    clock, start, end, _ = bounds
    if table.empty:
        fail("reference", "已声明的参考价格表不能为空。")
    by_symbol: dict[str, list[str]] = {}
    previous = None
    for row in table.itertuples(index=False):
        day = date_key(row.session_date, "reference_prices.session_date")
        moment = timestamp(row.as_of, clock, "reference_prices.as_of")
        day_matches(day, moment, "reference_prices.session_date")
        in_window(
            moment,
            start,
            end,
            "reference_prices.as_of",
            prior_close=(
                moment == end
                and day in marks
                and marks[day][0] == end
                and previous_session_close(meta, day, end)
            ),
        )
        symbol = text(row.symbol, "reference_prices.symbol")
        if symbol not in symbols(meta) or (
            marks and (day not in marks or moment != marks[day][0])
        ):
            fail("reference", "参考价格品种、交易日或时刻与证据不符。")
        positive(row.close, "reference_prices.close")
        ordered(previous, (day, symbol), REFERENCE)
        previous = (day, symbol)
        by_symbol.setdefault(symbol, []).append(day)
    if marks and (
        set(by_symbol) != set(symbols(meta))
        or any(days != list(marks) for days in by_symbol.values())
    ):
        fail("reference", "参考价格与日终账的交易日或品种集合不符。")


def warning(code: str, metrics: list[str], reason: str) -> dict[str, Any]:
    """返回 CLI 和平台可共同消费的非阻塞缺口。"""
    return {"code": code, "metrics": metrics, "reason": reason}


def verify_external_bundle(bundle_dir: str | Path) -> VerifiedBundle:
    """验证包并返回可消费标准表；缺损时抛出 BundleValidationError。"""
    root = Path(bundle_dir)
    path = root / META
    if (
        root.is_symlink()
        or not root.is_dir()
        or path.is_symlink()
        or not path.is_file()
    ):
        fail("bundle_path", "需要包含正常 bundle_meta.json 的标准包目录。")
    try:
        loaded = parse_json(path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            fail("invalid_json", "bundle_meta.json 必须是 JSON 对象。")
        scan_json(loaded)
        bounds = meta_bounds(loaded)
        tables, raw_files = checksums(loaded, root)
        data = {name: read_table(root / name, name) for name in tables}
    except (OSError, UnicodeError, RecursionError):
        fail("bundle_io", "标准包无法完整读取。")
    trades, unknown, forced = parse_trades(data[TRADES], loaded, bounds)
    expected = sessions(loaded)
    closed_count = len(trades)
    if (loaded["schema_version"] == "1.2") != (OPEN_LOTS in data):
        fail("open_lots", "期末未平仓必须使用 1.2 且提供逐笔余仓")
    if OPEN_LOTS in data:
        parse_open_lots(data, trades, loaded, bounds)
    cash, spans = day_cash(trades, data.get(EVENTS), bounds)
    native = loaded["native_metrics"]
    for key in OPTIONAL_NATIVE:
        if native.get(key) is not None:
            decimal(native[key], f"native_metrics.{key}")
    if (
        native.get("net_pnl") is not None
        and abs(
            money(native["net_pnl"], bounds[3], "native_metrics.net_pnl")
            - sum(t.net for t in trades.values())
            - (
                money(data[EQUITY].iloc[-1].unrealized_pnl, bounds[3], "unrealized_pnl")
                if OPEN_LOTS in data
                else 0
            )
        )
        > 1
    ):
        fail("native_metrics", "通用净盈亏字段与标准成交不符。")
    if native.get("closed_trade_count") is not None and (
        type(native["closed_trade_count"]) is not int
        or native["closed_trade_count"] != closed_count
    ):
        fail("native_metrics", "通用闭仓分片计数与标准成交不符。")
    marks = {}
    notices = []
    full = loaded["evidence_tier"] == "reconciled_daily_equity"
    if full:
        if EQUITY not in data:
            fail("evidence_tier", "完整层缺少日终权益表。")
        marks = daily_ledger(
            data[EQUITY], expected, trades, cash, spans, loaded, bounds
        )
        match_positions(data.get(POSITIONS), trades, marks, bounds)
        if POSITIONS not in data:
            notices.append(
                warning(
                    "positions_unavailable",
                    ["daily_positions"],
                    "未提供逐仓日终快照，账户现金与汇总权益已对平。",
                )
            )
    else:
        if EQUITY in data or POSITIONS in data:
            fail("evidence_tier", "交易层不能声明日终权益或持仓表。")
        notices.append(
            warning(
                "daily_equity_unavailable",
                ["daily_equity", "daily_sharpe", "daily_drawdown"],
                "只有已兑现现金证据，日终权益、样本覆盖及持仓浮动无法独立核验。",
            )
        )
    reference(data.get(REFERENCE), loaded, marks, bounds)
    if REFERENCE not in data:
        notices.append(
            warning(
                "reference_prices_unavailable",
                ["reference_prices"],
                "未提供同源参考收盘价。",
            )
        )
    if unknown:
        notices.append(
            warning(
                "cost_attribution_unavailable",
                sorted(unknown),
                "部分归因成本缺少证据，原值保留为空。",
            )
        )
    missing = sorted(
        OPTIONAL_NATIVE
        - {k for k, value in loaded["native_metrics"].items() if value is not None}
    )
    if missing:
        notices.append(
            warning(
                "native_statistics_unavailable", missing, "原生报告缺少可选风险统计。"
            )
        )
    if forced:
        notices.append(
            warning(
                "forced_liquidation",
                ["exit_reason"],
                f"闭仓中含 {forced} 个强制平仓分片。",
            )
        )
    if not closed_count:
        notices.append(
            warning("no_trades", ["win_rate"], "样本期间没有闭仓成交，胜率无定义。")
        )
    if loaded["coverage_status"] == "early_stop":
        notices.append(
            warning("early_stop", ["coverage"], "本次执行在请求截止前终止。")
        )
    from qrs.experiment.artifacts.canonical_checks import validate

    capabilities, undefined = validate(loaded, data, bounds)
    for key, reason in undefined.items():
        notices.append(warning("undefined_metric", [key], reason))
    immutable_meta = {
        key: loaded[key] for key in CORE_META if loaded.get(key) is not None
    }
    core = {
        "meta": immutable_meta,
        "trades": tables[TRADES],
        **({"open_lots": tables[OPEN_LOTS]} if OPEN_LOTS in tables else {}),
        "raw": sorted(
            (item for item in raw_files if item["scope"] == "core"),
            key=lambda item: item["path"],
        ),
    }
    return VerifiedBundle(
        meta=loaded,
        trades=data[TRADES],
        open_lots=data.get(OPEN_LOTS),
        daily_equity=data.get(EQUITY),
        daily_positions=data.get(POSITIONS),
        reference_prices=data.get(REFERENCE),
        cash_events=data.get(EVENTS),
        content_digest=canonical_digest(
            {
                **loaded,
                "table_files": sorted(tables.values(), key=lambda item: item["path"]),
                "raw_files": sorted(raw_files, key=lambda item: item["path"]),
            }
        ),
        core_digest=canonical_digest(core),
        warnings=notices,
        weights=data.get(WEIGHTS),
        orders=data.get(ORDERS),
        capabilities=capabilities,
        undefined_metrics=undefined,
    )


def receipt(bundle: VerifiedBundle) -> dict[str, Any]:
    """产生精简且机器可读的成功回执。"""
    return {
        "status": "verified",
        "engine_id": bundle.meta["engine_id"],
        "native_run_id": bundle.meta["native_run_id"],
        "evidence_tier": bundle.meta["evidence_tier"],
        "coverage_status": bundle.meta["coverage_status"],
        "trade_count": len(bundle.trades),
        "sample_days": len(bundle.daily_equity)
        if bundle.daily_equity is not None
        else 0,
        "content_digest": bundle.content_digest,
        "core_digest": bundle.core_digest,
        "warnings": bundle.warnings,
        "capabilities": bundle.capabilities,
        "undefined_metrics": bundle.undefined_metrics,
    }


def main() -> int:
    """运行独立只读验证器，JSON 发往标准输出，诊断发往标准错误。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle_dir", type=Path, help="含 bundle_meta.json 的目录")
    args = parser.parse_args()
    try:
        info = verify_external_bundle(args.bundle_dir)
    except BundleValidationError as error:
        print(
            json.dumps(
                {"status": "rejected", "code": error.code, "message": str(error)},
                ensure_ascii=False,
            )
        )
        print(f"拒绝 [{error.code}] {error}", file=sys.stderr)
        return 2
    for item in info.warnings:
        print(f"警告 [{item['code']}] {item['reason']}", file=sys.stderr)
    print(json.dumps(receipt(info), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.modules["validate_bundle"] = sys.modules[__name__]
    raise SystemExit(main())
