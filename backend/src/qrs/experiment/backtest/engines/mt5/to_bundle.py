"""把已完成的 MT5 原生历史回测转换为可移植的标准导入包。

读取原生报告、成交和可选账户采样。以独立策略登记或显式参数映射核对身份，
在校验后保存原始字节及规范表。本工具只读取本地文件，无终端操作入口。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import tempfile
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby
from math import isfinite
from pathlib import Path
from typing import Any

MT5_FREQUENCIES = {
    "M1": "1m",
    "M5": "5m",
    "M10": "10m",
    "M15": "15m",
    "M30": "30m",
    "H1": "1h",
    "H4": "4h",
    "D1": "1d",
}
DEAL_FIELDS = {
    "time",
    "deal_id",
    "position_id",
    "symbol",
    "type",
    "entry",
    "reason",
    "volume",
    "price",
    "profit",
    "swap",
    "commission",
    "fee",
}
ACCOUNT_FIELDS = {
    "time",
    "symbol",
    "currency",
    "contract_size",
    "balance",
    "equity",
    "position_id",
    "signed_lots",
    "bid",
    "ask",
}
BAR_FIELDS = {"time", "eligible", "open", "close"}
ISO_MINOR_UNITS = {
    "AUD": 2,
    "BRL": 2,
    "CAD": 2,
    "CHF": 2,
    "CNY": 2,
    "EUR": 2,
    "GBP": 2,
    "HKD": 2,
    "INR": 2,
    "JPY": 0,
    "KRW": 0,
    "KWD": 3,
    "MXN": 2,
    "NZD": 2,
    "SEK": 2,
    "SGD": 2,
    "USD": 2,
    "ZAR": 2,
}
SIDE = {"DEAL_TYPE_BUY": "long", "DEAL_TYPE_SELL": "short"}
SECRET_FIELDS = {
    "account",
    "accountid",
    "accountlogin",
    "accountnumber",
    "authorization",
    "brokeraccount",
    "brokerlogin",
    "brokerserver",
    "credential",
    "credentials",
    "login",
    "server",
    "serveraddress",
    "token",
    "username",
    "userid",
    "proxyuser",
    "metatraderaccount",
    "mt5account",
    "mt5login",
    "mt5server",
    "mcpkey",
    "apitoken",
    "cookie",
    "cookies",
    "mcpsessionid",
    "mcpserver",
    "proxylogin",
}
SECRET_MARKERS = (
    "password",
    "passwd",
    "apikey",
    "accesstoken",
    "refreshtoken",
    "mcpkey",
    "mcptoken",
    "clientsecret",
    "privatekey",
    "bottoken",
    "authtoken",
)
SECRET_TEXT = re.compile(
    r"(?i)authorization\s*[:=]\s*(?:bearer|basic)\s+\S+|\bbearer\s+\S+|"
    r"://[^/\s:@]+:[^/\s@]+@|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:login|account(?:_number|_id)?|server|password|passwd|api[_-]?key|"
    r"access[_-]?token|mcp[_-]?(?:token|key))\s*[:=]\s*[^\s,;]+"
)
RAW_NAMES = {
    "mt5_report": "native-report.json",
    "mt5_deals": "native-deals.csv",
    "mt5_submission": "native-submission.json",
    "mt5_account": "native-account.csv",
    "mt5_bars": "native-bars.csv",
    "mt5_replay_report": "replay-report.json",
    "mt5_replay_deals": "replay-deals.csv",
}


class Mt5BundleInputError(ValueError):
    """表示可向操作者安全说明的适配器拒绝原因。"""


def fail(message: str) -> None:
    """用固定类别拒绝输入，错误输出不回显原值。"""
    raise Mt5BundleInputError(message)


def deny_secrets(value: object) -> None:
    """拒绝登录、密码、代理令牌等结构化字段和常见嵌入式凭据。"""
    if isinstance(value, dict):
        for key, item in value.items():
            deny_field(key)
            deny_secrets(item)
    elif isinstance(value, list):
        for item in value:
            deny_secrets(item)
    elif isinstance(value, float) and not isfinite(value):
        fail("JSON 数值需为有限值")
    elif isinstance(value, str) and SECRET_TEXT.search(value):
        fail("发现疑似凭据文本，拒绝复制原件")


def deny_field(name: str) -> None:
    """识别常见原生登录字段，保留币种、余额等行情数据字段。"""
    token = re.sub(r"[^a-z0-9]", "", name.lower())
    if token in SECRET_FIELDS or any(marker in token for marker in SECRET_MARKERS):
        fail("发现疑似凭据字段，拒绝打包")


def unique_object(items: list[tuple[str, Any]]) -> dict:
    """拒绝 JSON 重复字段，避免安全检查与解析器取值不一致。"""
    obj = dict(items)
    if len(obj) != len(items):
        fail("JSON 存在重复字段")
    return obj


def safe_json(raw: bytes) -> dict:
    """解析一个有限且无凭据的 JSON 对象。"""
    obj = json.loads(
        raw.decode("utf-8-sig"),
        object_pairs_hook=unique_object,
        parse_constant=lambda _: fail("JSON 数值需为有限值"),
    )
    if not isinstance(obj, dict):
        fail("JSON 根节点应为对象")
    deny_secrets(obj)
    return obj


def safe_csv(raw: bytes, required: set[str]) -> list[dict[str, str]]:
    """保留原行顺序，拒绝缺列、重复表头、非矩形行与疑似凭据。"""
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
    fields = reader.fieldnames or []
    if len(fields) != len(set(fields)) or not required.issubset(fields):
        fail("CSV 列名重复或缺少约定的原生字段")
    for key in fields:
        deny_field(key)
    rows = list(reader)
    for row in rows:
        if None in row or None in row.values():
            fail("原生 CSV 行与表头字段数不同")
        deny_secrets(row)
    return rows


def amount(value: object) -> Decimal:
    """解析有限原生数字，以十进制保持对账精度。"""
    if isinstance(value, bool):
        fail("金额和数量必须为有限十进制数字")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        fail("无法读取原生金额或数量")
    if not number.is_finite():
        fail("金额和数量必须为有限十进制数字")
    return number


def numeric(value: Decimal) -> float:
    """发布标准表数值前检查表示范围。"""
    result = float(value)
    if not isfinite(result):
        fail("数字超出标准表可表示范围")
    return result


def stamp(value: str) -> datetime:
    """解析 MT5 券商原生钟面秒，不猜测时区。"""
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2}", value
    ):
        fail("MT5 原生 CSV 需要 YYYY.MM.DD HH:MM:SS 的服务器钟面")
    return datetime.strptime(value, "%Y.%m.%d %H:%M:%S")


def source_file(path: Path) -> bytes:
    """只接受显式给出的非空输入文件，不递归收集终端目录。"""
    if not path.is_file():
        fail("缺少明确指定的原件文件")
    raw = path.read_bytes()
    if not raw:
        fail("原件不可为空")
    return raw


def raw_packet(raw: bytes) -> tuple[dict, dict, dict, str]:
    """核验一个真实原生单次回测的状态、身份与币种口径。"""
    packet = safe_json(raw)
    config, report, status = (packet[k] for k in ("configuration", "report", "status"))
    native_id = str(report["run_id"])
    if (
        not re.fullmatch(r"[1-9]\d{0,19}", native_id)
        or native_id != str(config["run_id"])
        or native_id != str(status["run_id"])
        or status["tester_status"] != "stopped"
        or config["tester_mode"] != "backtest"
        or config.get("profit_in_pips") is not False
        or config.get("visual_mode", False) is not False
        or config.get("optimization", False) is not False
        or config.get("forward_mode", 0) not in (0, "disabled", None)
        or any(
            str(config.get(field, "")).lower() in {"live", "paper", "real", "trade"}
            for field in ("mode", "execution_mode", "trading_mode")
        )
        or config.get("live", False) is not False
        or report["symbol"] != config["symbol"]
        or config["period"] not in MT5_FREQUENCIES
    ):
        fail("仅接受身份一致、非视觉、已停止的单次货币计价测试器运行")
    if type(report["generated_bars"]) is not int or report["generated_bars"] <= 0:
        fail("原生报告缺少正数的生成柱数量")
    if report.get("withdrawal", 0) != 0:
        fail("此 MT5 适配器不接受外部资金进出")
    if not isinstance(config["model"], str) or not config["model"].strip():
        fail("缺少原生测试器报价模型")
    return config, report, status, native_id


def registration_model(
    strategy_id: str,
    program: str,
    registration_path: Path | dict | None,
    model_path: Path | dict | None,
    market: str,
    timeframe: str,
) -> dict:
    """从本机策略登记或显式严格参数模型载入唯一有效映射。"""
    if (registration_path is None) == (model_path is None):
        fail("必须明确选择登记或严格参数模型")
    if registration_path is not None:
        catalog = object_input(registration_path)
        rows = [
            r
            for r in catalog["strategies"]
            if r["definition"]["strategy_id"] == strategy_id
        ]
        if len(rows) != 1:
            fail("策略登记须唯一匹配")
        selected = rows[0]
        definition = selected["definition"]
        compatibility = definition["compatibility"]
        if (
            "mt5" not in definition["backtest_engines"]
            or compatibility["modes"] != ["backtest"]
            or market.casefold()
            not in {name.casefold() for name in compatibility["markets"]}
            or timeframe not in compatibility["frequencies"]
        ):
            fail("只允许登记为外部回测的 MT5 策略")
    else:
        selected = object_input(model_path)
        if (
            set(selected) != {"strategy_id", "program", "parameters"}
            or selected["strategy_id"] != strategy_id
        ):
            fail("显式参数模型字段或策略身份不符")
    if selected["program"] != program or not isinstance(selected["parameters"], dict):
        fail("MT5 程序名称与已声明策略的参数模型不符")
    mapping = selected["parameters"]
    names = set()
    for native, item in mapping.items():
        deny_field(native)
        name = item.get("name")
        if (
            set(item) - {"name", "kind", "description"}
            or not re.fullmatch(r"[A-Za-z_]\w*", native, re.ASCII)
            or not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]*", name)
            or name in names
            or item.get("kind") not in {"str", "int", "float", "bool"}
        ):
            fail("参数映射字段无效或存在重名")
        names.add(name)
    return mapping


def coerce(text: str, kind: str) -> object:
    """以已声明的原生输入类型严格解析数值与布尔值。"""
    if kind == "str":
        return text
    if kind == "int":
        if not re.fullmatch(r"[+-]?\d+", text):
            fail("登记为整数的 MT5 输入不是整数")
        return int(text)
    if kind == "bool":
        if text.lower() not in {"true", "false", "1", "0"}:
            fail("登记为布尔值的 MT5 输入不能解析")
        return text.lower() in {"true", "1"}
    return numeric(amount(text))


def parameters(raw: bytes | None, native_id: str, mapping: dict) -> dict:
    """按同一运行号从原生提交提取登记参数，缺席参数保留 null。"""
    result = {item["name"]: None for item in mapping.values()}
    if raw is None:
        return result
    obj = safe_json(raw)
    if str(obj["run"]["run_id"]) != native_id or not isinstance(
        obj["config"]["inputs"], list
    ):
        fail("原生提交与已完成运行身份不一致")
    if (
        obj["config"].get("tester_mode", "backtest") != "backtest"
        or obj["config"].get("live", False) is not False
        or any(
            str(obj["config"].get(field, "")).lower()
            in {"live", "paper", "real", "trade"}
            for field in ("mode", "execution_mode", "trading_mode")
        )
    ):
        fail("原生提交显式声明了非测试器模式")
    names = set()
    for item in obj["config"]["inputs"]:
        if not isinstance(item, str):
            fail("原生提交参数必须包含键值文本")
        key, delim, text = item.partition("=")
        if not delim or not key or key in names or "||" in text:
            fail("原生提交存在无效、优化或重复输入")
        deny_field(key)
        names.add(key)
        if key in mapping:
            contract = mapping[key]
            result[contract["name"]] = coerce(text, contract["kind"])
    return result


def reconcile_replay(
    original: bytes, replay: bytes, source_fills: list[dict], replay_fills: list[dict]
) -> dict:
    """比较同配置重跑，保留已发布的初始止损及全部原生成交。"""
    _, _, status, _ = raw_packet(replay)
    first, other = safe_json(original), safe_json(replay)
    for section, ignore in (
        ("configuration", {"run_id", "mql5_program_path"}),
        ("report", {"run_id"}),
    ):
        if {k: v for k, v in first[section].items() if k not in ignore} != {
            k: v for k, v in other[section].items() if k not in ignore
        }:
            fail("重跑原生配置或报告与已冻结的事实有差异")
    if len(source_fills) != len(replay_fills):
        fail("重跑原生成交数量与初次回测有差异")
    for row, observed in zip(source_fills, replay_fills, strict=True):
        if {k: v for k, v in row.items() if k != "initial_stop"} != {
            k: v for k, v in observed.items() if k != "initial_stop"
        }:
            fail("重跑原生成交与旧账有差异")
        if "initial_stop" in row and row["initial_stop"] != observed.get(
            "initial_stop"
        ):
            fail("MT5 重跑不能改写已登记的原生初始止损")
    return status


def object_input(value: Path | dict) -> dict:
    """接受显式配置字典，或读取相同结构的 JSON 文件。"""
    if isinstance(value, dict):
        deny_secrets(value)
        return value.copy()
    return safe_json(source_file(Path(value)))


def iso_clock(value: str) -> datetime:
    """读取规范无偏移服务器钟面，并要求明确时与分。"""
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?", value
    ):
        fail("MT5 标准身份须提供无时区偏移的 ISO 日期时间")
    return datetime.fromisoformat(value)


def request_dates(config: dict) -> tuple[datetime, datetime]:
    """从原生测试器配置读取半开服务器日期边界。"""
    return tuple(
        datetime.combine(date.fromisoformat(config[f"date_{key}"]), datetime.min.time())
        for key in ("from", "to")
    )


def observed_boundary(
    status: dict, requested: tuple[datetime, datetime]
) -> tuple | None:
    """读取独立运行结束证据，保持实际半开区间及早停原因。"""
    if "actual_end" not in status:
        if any(
            k in status
            for k in ("actual_start", "termination_reason", "coverage_status")
        ):
            fail("原生实际覆盖声明缺少独立结束边界")
        return None
    begin = (
        iso_clock(status["actual_start"]) if "actual_start" in status else requested[0]
    )
    end = iso_clock(status["actual_end"])
    coverage = "complete" if (begin, end) == requested else "early_stop"
    reason = status.get("termination_reason")
    if (
        not requested[0] <= begin < end <= requested[1]
        or status.get("coverage_status", coverage) != coverage
        or (
            coverage == "early_stop"
            and (
                end >= requested[1] or not isinstance(reason, str) or not reason.strip()
            )
        )
        or (coverage == "complete" and reason is not None)
    ):
        fail("原生实际覆盖或终止原因与请求时段冲突")
    return begin, end, coverage, reason


def verify_tail(
    sessions: list[str],
    expected: list[str] | None,
    actual: tuple[datetime, datetime],
    independent_end: bool,
) -> None:
    """无日历或独立结束证据时，拒绝遗漏实际区间末段的工作日。"""
    if not sessions:
        fail("原生账户和报价没有可核验的观察日")
    if expected is not None:
        if sessions != expected:
            fail("原生账户和独立交易日历不一致")
        return
    if independent_end:
        return
    current = date.fromisoformat(sessions[-1]) + timedelta(days=1)
    cutoff = (actual[1] - timedelta(microseconds=1)).date()
    while current <= cutoff:
        if current.weekday() < 5:
            fail("原生观察缺失窗口尾段工作日，需要独立交易日历或实际终止证据")
        current += timedelta(days=1)


def identity_context(
    value: Path | dict, config: dict, status: dict
) -> tuple[dict, tuple[datetime, datetime], Decimal]:
    """核实规范身份与原生请求，并返回可核验的实际时段及货币精度。"""
    identity = object_input(value)
    required = {
        "strategy_id",
        "market",
        "symbol",
        "timeframe",
        "currency",
        "currency_decimals",
        "requested_start",
        "requested_end",
        "actual_start",
        "actual_end",
    }
    optional = {
        "coverage_status",
        "termination_reason",
        "commission_per_lot",
        "model_sha256",
        "expected_sessions",
        "hypothesis",
        "description",
        "performance",
    }
    derived = {
        "schema_version",
        "engine_id",
        "time_basis",
        "initial_capital",
        "native_metrics",
        "parameters",
        "cost_model",
        "raw_files",
        "table_files",
        "native_run_id",
        "evidence_tier",
    }
    if (
        not required.issubset(identity)
        or set(identity) - required - optional - derived
        or identity.get("engine_id", "mt5") != "mt5"
        or identity.get("time_basis", "server_clock") != "server_clock"
        or identity.get("schema_version", "1.0") != "1.0"
    ):
        fail("规范 MT5 身份有缺项或未知字段")
    for label in ("strategy_id", "symbol", "market"):
        if not isinstance(identity[label], str) or not re.fullmatch(
            r"[^\s]+", identity[label]
        ):
            fail("规范品种、市场和策略标识不能为空或含空白")
    precision = identity["currency_decimals"]
    if type(precision) is not int or not 0 <= precision <= 8:
        fail("账户货币精度必须为 0 至 8 的整数")
    start, end, actual_start, actual_end = (
        iso_clock(identity[key])
        for key in ("requested_start", "requested_end", "actual_start", "actual_end")
    )
    expected = request_dates(config)
    if (
        (start, end) != expected
        or identity["symbol"] != config["symbol"]
        or identity["currency"] != config["deposit_currency"]
        or not re.fullmatch(r"[A-Z][A-Z0-9]{2,7}", identity["currency"])
        or identity["timeframe"] != MT5_FREQUENCIES[config["period"]]
        or not start <= actual_start < actual_end <= end
    ):
        fail("规范品种、周期、币种或时间边界不符合原生请求")
    coverage = identity.get("coverage_status", "complete")
    if (
        coverage == "complete"
        and (actual_start, actual_end) != (start, end)
        or coverage == "early_stop"
        and actual_end >= end
        or coverage not in {"complete", "early_stop"}
    ):
        fail("完整覆盖与提前停止使用不同的实际覆盖边界")
    reason = identity.get("termination_reason")
    if (
        coverage == "early_stop" and (not isinstance(reason, str) or not reason.strip())
    ) or (coverage == "complete" and reason is not None):
        fail("仅提前停止时须声明实际停止原因")
    verified_end = observed_boundary(status, expected)
    if verified_end is not None and verified_end != (
        actual_start,
        actual_end,
        coverage,
        reason,
    ):
        fail("规范实际覆盖与原生独立结束证据不符")
    model_hash = identity.get("model_sha256")
    if model_hash is not None and (
        not isinstance(model_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", model_hash)
    ):
        fail("模型摘要需为 64 位小写十六进制 SHA-256")
    if amount(identity.get("commission_per_lot", 0)) < 0:
        fail("额外每手双边佣金不能为负")
    identity["coverage_status"] = coverage
    return identity, (actual_start, actual_end), Decimal(1).scaleb(-precision)


def currency_precision(config: dict, report: dict, supplied: int | None) -> int:
    """优先取原生货币位数，其次明确指定值和常见 ISO 货币主单位。"""
    keys = (
        "currency_decimals",
        "currency_digits",
        "deposit_currency_digits",
        "account_currency_digits",
    )
    observed = [
        source[key] for source in (config, report) for key in keys if key in source
    ]
    if supplied is not None:
        observed.append(supplied)
    if not observed:
        observed = [ISO_MINOR_UNITS.get(config["deposit_currency"])]
    if (
        any(type(x) is not int or not 0 <= x <= 8 for x in observed)
        or len(set(observed)) != 1
    ):
        fail("缺少可确认或一致的账户币种精度")
    return observed[0]


def deal_cash(
    row: dict, extra: Decimal
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """拆解原生现金，保留融资有号值、费用支出及返佣的资金流向。"""
    commission, fee = (amount(row[key]) for key in ("commission", "fee"))
    charge = max(Decimal(0), -commission) + amount(row["volume"]) * extra / 2
    expense = max(Decimal(0), -fee)
    rebate = max(Decimal(0), commission) + max(Decimal(0), fee)
    return amount(row["profit"]), amount(row["swap"]), charge, expense, rebate


def net_amount(values) -> Decimal:
    """按现金守恒定义加总闭合仓位或一腿成交的净损益。"""
    gross, financing, commission, fees, other = values
    return gross + financing - commission - fees + other


def booked(value: Decimal, unit: Decimal) -> float:
    """只消去浮点尾差，拒绝真实金额超过冻结的货币记账位数。"""
    rounded = value.quantize(unit)
    if abs(value - rounded) > min(Decimal("0.0000001"), unit / 100):
        fail("实际金额不能按声明币种精度完整记账")
    result = numeric(rounded)
    if Decimal(str(result)) != rounded:
        fail("原生金额超过规范数值的精确表示范围")
    return result


def check_trade_counts(report: dict, trades: list[dict], deal_count: int) -> None:
    """逐项核对原生计数，零成交且零闭仓时允许终端省略方向明细。"""
    for key, actual in (("deals", deal_count), ("trades", len(trades))):
        if type(report.get(key)) is not int or report[key] != actual:
            fail("完整仓位方向、笔数或原生现金与报告不相符")
    empty = deal_count == 0 and not trades
    for side in ("long", "short"):
        key = side + "_trades"
        if empty and key not in report:
            continue
        if type(report.get(key)) is not int or report[key] != sum(
            row["side"] == side for row in trades
        ):
            fail("完整仓位方向、笔数或原生现金与报告不相符")


def normalize_deals(rows, report, actual, extra, tolerance) -> tuple[list[dict], dict]:
    """将原始有序成交独立对账，按完整仓位及日现金流归组。"""
    by_position, by_day, seen = defaultdict(list), defaultdict(list), set()
    last = datetime.min
    for raw in rows:
        time = stamp(raw["time"])
        ticket = raw["deal_id"]
        if (
            time < last
            or not actual[0] <= time < actual[1]
            or raw["symbol"] != report["symbol"]
            or not re.fullmatch(r"[1-9]\d*", raw["position_id"])
            or not re.fullmatch(r"[1-9]\d*", ticket)
            or ticket in seen
            or raw["type"] not in SIDE
            or raw["entry"] not in {"DEAL_ENTRY_IN", "DEAL_ENTRY_OUT"}
            or amount(raw["volume"]) <= 0
            or amount(raw["price"]) <= 0
            or not raw["reason"]
        ):
            fail("成交顺序、时段、品种、仓位或成交数值不符")
        entry = deal_cash(raw, extra)
        by_position[raw["position_id"]].append((raw, time, entry))
        by_day[time.date().isoformat()].append((raw, time, entry))
        last = time
        seen.add(ticket)

    trades = []
    for trade_id, events in by_position.items():
        if len(events) != 2:
            fail("当前 MT5 适配器只接受一笔开仓和一笔平仓的完整仓位")
        (opening, start, from_cash), (closing, end, to_cash) = events
        if (
            opening["entry"] != "DEAL_ENTRY_IN"
            or closing["entry"] != "DEAL_ENTRY_OUT"
            or opening["type"] == closing["type"]
            or amount(opening["volume"]) != amount(closing["volume"])
        ):
            fail("仓位的进出方向或成交手数无法对账")
        side = SIDE[opening["type"]]
        if "initial_stop" in opening:
            stop = amount(opening["initial_stop"])
            start_price = amount(opening["price"])
            if stop < 0 or (
                stop > 0 and (start_price - stop) * (1 if side == "long" else -1) <= 0
            ):
                fail("MT5 初始止损与开仓方向不相容")
        gross, financing, commission, fees, other = (
            a + b for a, b in zip(from_cash, to_cash, strict=True)
        )
        values = (gross, financing, commission, fees, other)
        unknown = {"slippage": "原生成交没有对照报价"}
        if other:
            unknown["other_cash_adjustment"] = "原生佣金或手续费返还"
        trades.append(
            {
                "trade_id": trade_id,
                "symbol": report["symbol"],
                "entry_time": start.isoformat(),
                "exit_time": end.isoformat(),
                "side": side,
                "quantity": numeric(amount(opening["volume"])),
                "entry_price": numeric(amount(opening["price"])),
                "exit_price": numeric(amount(closing["price"])),
                "gross_pnl": booked(gross, tolerance),
                "net_pnl": booked(net_amount(values), tolerance),
                "commission": booked(commission, tolerance),
                "fees": booked(fees, tolerance),
                "financing": booked(financing, tolerance),
                "slippage": None,
                "other_cash_adjustment": booked(other, tolerance),
                "unknown_cost_reasons": json.dumps(unknown, ensure_ascii=False),
                "exit_reason": closing["reason"],
                "entry_session": start.date().isoformat(),
                "exit_session": end.date().isoformat(),
                "entry_cash_pnl": booked(net_amount(from_cash), tolerance),
            }
        )
    check_trade_counts(report, trades, len(rows))
    result = sum((net_amount(deal_cash(row, Decimal(0))) for row in rows), Decimal(0))
    profit = amount(report["profit"])
    if abs(result - profit) > tolerance or (not rows and profit != 0):
        fail("完整仓位方向、笔数或原生现金与报告不相符")
    return sorted(
        trades, key=lambda row: (row["exit_time"], row["entry_time"], row["trade_id"])
    ), by_day


def account_snapshots(rows):
    """按同一原生日末时刻聚合账户和独立仓位，兼容旧单仓及空仓记录。"""
    monetary = ("contract_size", "balance", "equity", "bid", "ask")
    for _, group in groupby(rows, key=lambda row: row["time"]):
        items = list(group)
        sample = items[0]
        positions = {}
        for row in items:
            if any(
                row.get(k) != sample.get(k)
                for k in ("symbol", "currency", "tick_time_msc")
            ) or any(amount(row[k]) != amount(sample[k]) for k in monetary):
                fail("同一日末的仓位行必须来自相同的账户、报价与时刻")
            key = row["position_id"]
            lots = amount(row["signed_lots"])
            if not lots:
                if len(items) != 1 or key != "0":
                    fail("空仓日须以唯一的零仓位行记录")
                if any(
                    amount(row.get(k, 0)) != 0
                    for k in ("position_profit", "position_swap")
                ):
                    fail("空仓行的原生浮盈和未结隔夜费必须为零")
            elif not re.fullmatch(r"[1-9]\d*", key) or key in positions:
                fail("同一日末的原生持仓编号必须有效且唯一")
            else:
                positions[key] = row
        yield sample, positions


def account_profit(value, row, currency, when):
    """按盈亏发生时的直接双边汇率换算，收益按卖价、亏损按买价。"""
    foreign = row.get("profit_currency", currency)
    if foreign == currency:
        return value
    if (
        not re.fullmatch(r"[A-Z]{3}", foreign)
        or row.get("fx_symbol") != foreign + currency
    ):
        fail("缺少盈亏币种到账户币种的直接换汇证据")
    bid, ask = amount(row["fx_bid"]), amount(row["fx_ask"])
    # MT5 的两种时间戳都使用同一服务器时钟，在同一基准上比较年龄。
    milliseconds = int(when.replace(tzinfo=UTC).timestamp()) * 1000
    if (
        not 0 < bid <= ask
        or not -999 <= milliseconds - int(row["fx_time_msc"]) <= 60_000
    ):
        fail("盈亏换汇报价倒挂、过期或来自未来时刻")
    return value * (bid if value >= 0 else ask)


def validate_prices(row):
    """允许只记录开收价，完整报价必须可绘制且上下界自洽。"""
    opening, close = amount(row["open"]), amount(row["close"])
    if min(opening, close) <= 0:
        fail("原生区间行情价格无效")
    if "high" in row or "low" in row:
        if not {"high", "low"} <= row.keys() or not (
            0 < amount(row["low"]) <= min(opening, close)
            and max(opening, close) <= amount(row["high"])
        ):
            fail("原生行情高低价缺失或与开收价不符")


def notional_size(samples, currency):
    """仅在合约乘数固定、报价损益直接按账户币种结算时计算双边名义额。"""
    sizes = {amount(row["contract_size"]) for row in samples}
    if len(sizes) != 1 or any(
        row["currency"] != currency or row.get("profit_currency", currency) != currency
        for row in samples
    ):
        return None
    size = sizes.pop()
    return size if size > 0 else None


def daily_observations(
    samples,
    bars,
    fillings,
    config,
    report,
    status,
    identity,
    actual,
    initial,
    extra,
    tolerance,
):
    """核实完整交易日、日末报价、账户与成交，并计算标准日表。"""
    last_time = datetime.min
    prices = {}
    eligible = 0
    for row in bars:
        moment = stamp(row["time"])
        if (
            moment <= last_time
            or row["eligible"] not in {"0", "1"}
            or row.get("symbol", config["symbol"]) != config["symbol"]
            or row.get("period", config["period"]) != config["period"]
        ):
            fail("原生行情时间、品种、周期或有效标志有误")
        last_time = moment
        in_range = actual[0] <= moment < actual[1]
        if row["eligible"] == "1":
            eligible += 1
            if not in_range:
                fail("原生已处理行情柱超出实际覆盖时段")
        if in_range:
            validate_prices(row)
            prices[moment.date().isoformat()] = (moment, amount(row["close"]))
    sessions = list(prices)
    if eligible != report["generated_bars"]:
        fail("原生处理柱计数或独立交易日清单无法与实际行情对齐")
    independent_end = observed_boundary(status, request_dates(config)) is not None
    verify_tail(
        sessions,
        identity.get("expected_sessions", status.get("expected_sessions")),
        actual,
        independent_end,
    )
    daily, positions, quotes = [], [], []
    open_positions, entry_prices = {}, {}
    balance, overlays = initial, Decimal(0)
    contract = amount(samples[0]["contract_size"]) if samples else Decimal(0)
    if not samples or contract <= 0:
        fail("日终原生账户采样不可为空，且需正合约乘数")
    order = []
    for sample, holdings in account_snapshots(samples):
        moment = stamp(sample["time"])
        day = moment.date().isoformat()
        if (
            not actual[0] <= moment < actual[1]
            or day not in prices
            or (order and day <= order[-1])
            or sample["symbol"] != identity["symbol"]
            or sample["currency"] != identity["currency"]
            or amount(sample["contract_size"]) != contract
        ):
            fail("原生账户日期、品种、币种或合约乘数不符")
        order.append(day)
        for row, when, cash in fillings.pop(day, []):
            if when > moment:
                fail("日终采样早于当日一笔实际成交")
            balance += net_amount(deal_cash(row, Decimal(0)))
            overlays += amount(row["volume"]) * extra / 2
            direction = 1 if row["type"] == "DEAL_TYPE_BUY" else -1
            key = row["position_id"]
            signed = open_positions.get(key, Decimal(0)) + direction * amount(
                row["volume"]
            )
            if signed:
                open_positions[key] = signed
            else:
                open_positions.pop(key, None)
            if row["entry"] == "DEAL_ENTRY_OUT":
                if key not in entry_prices:
                    fail("原生持仓缺少对应开仓日的观察")
                entry_price = entry_prices.pop(key)
                marked_profit = (
                    -direction
                    * (amount(row["price"]) - entry_price)
                    * amount(row["volume"])
                    * contract
                )
                marked_profit = account_profit(
                    marked_profit, row, identity["currency"], when
                )
                if abs(marked_profit - cash[0]) > tolerance:
                    fail("线性合约价格盈亏无法直接换算到账户币种")
            elif key not in entry_prices:
                entry_prices[key] = amount(row["price"])
        reported = {key: amount(row["signed_lots"]) for key, row in holdings.items()}
        native_cash, native_equity = (
            amount(sample[key]) for key in ("balance", "equity")
        )
        bid, ask = (amount(sample[key]) for key in ("bid", "ask"))
        if (
            open_positions != reported
            or abs(balance - native_cash) > tolerance
            or not 0 < bid <= ask
            or bid != prices[day][1]
            or moment < prices[day][0]
            or native_equity - overlays <= 0
            or (not holdings and native_cash != native_equity)
        ):
            fail("日终净资金、持仓或已对拍的实际报价不相符")
        as_of = moment.isoformat()
        unrealized = native_equity - native_cash
        daily.append(
            {
                "session_date": day,
                "as_of": as_of,
                "cash": booked(native_cash - overlays, tolerance),
                "equity": booked(native_equity - overlays, tolerance),
                "unrealized_pnl": booked(unrealized, tolerance),
            }
        )
        marked_total = Decimal(0)
        for key, row in sorted(holdings.items()):
            lots = reported[key]
            marked = unrealized
            if len(holdings) > 1 or {"position_profit", "position_swap"} <= row.keys():
                profit = amount(row.get("position_profit"))
                liquidation = bid if lots > 0 else ask
                if (
                    abs(
                        account_profit(
                            (liquidation - entry_prices[key]) * lots * contract,
                            row,
                            identity["currency"],
                            moment,
                        )
                        - profit
                    )
                    > tolerance
                ):
                    fail("仓位原生浮盈与平仓侧报价、开仓价和手数不符")
                marked = profit + amount(row.get("position_swap"))
            marked_total += marked
            positions.append(
                {
                    "session_date": day,
                    "trade_id": key,
                    "quantity": numeric(abs(lots)),
                    "marked_pnl": booked(marked, tolerance),
                }
            )
        if abs(marked_total - unrealized) > tolerance:
            fail("日末各仓浮盈和隔夜费之和与原生权益不符")
        quotes.append(
            {
                "session_date": day,
                "as_of": as_of,
                "symbol": identity["symbol"],
                "close": numeric(bid),
            }
        )
    if order != sessions or fillings or open_positions:
        fail("原生日终快照未覆盖完整交易日或期末仍有仓位")
    return sessions, daily, positions, quotes


def parquet_tables(
    trades: list[dict],
    daily: list[dict] | None,
    positions: list[dict] | None,
    prices: list[dict] | None,
) -> dict:
    """固定 Arrow 字段类型，零交易和零持仓也生成完整表头。"""
    import pyarrow as pa

    seq = {
        "trades.parquet": (
            trades,
            {
                "trade_id": str,
                "symbol": str,
                "entry_time": str,
                "exit_time": str,
                "side": str,
                "quantity": float,
                "entry_price": float,
                "exit_price": float,
                "gross_pnl": float,
                "net_pnl": float,
                "commission": float,
                "fees": float,
                "financing": float,
                "slippage": float,
                "other_cash_adjustment": float,
                "unknown_cost_reasons": str,
                "exit_reason": str,
                "entry_session": str,
                "exit_session": str,
                "entry_cash_pnl": float,
            },
        ),
        "daily_equity.parquet": (
            daily,
            {
                "session_date": str,
                "as_of": str,
                "cash": float,
                "equity": float,
                "unrealized_pnl": float,
            },
        ),
        "daily_positions.parquet": (
            positions,
            {
                "session_date": str,
                "trade_id": str,
                "quantity": float,
                "marked_pnl": float,
            },
        ),
        "reference_prices.parquet": (
            prices,
            {"session_date": str, "as_of": str, "symbol": str, "close": float},
        ),
    }
    types = {str: pa.string(), float: pa.float64()}
    return {
        key: pa.Table.from_pylist(
            rows, schema=pa.schema([(col, types[typ]) for col, typ in cols.items()])
        )
        for key, (rows, cols) in seq.items()
        if rows is not None
    }


def publish_bundle(destination: Path, meta: dict, raw: dict, tables: dict) -> None:
    """在同文件系统校验暂存件，使用专用发布锁阻止目标冲突。"""
    import pyarrow.parquet as pq

    from qrs.experiment.artifacts.validate_bundle import (
        file_sha256,
        verify_external_bundle,
    )

    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    claim = parent / f".{destination.name}.mt5-bundle-lock"
    fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        if destination.exists() or destination.is_symlink():
            fail("输出目录已存在")
        with tempfile.TemporaryDirectory(
            prefix=".mt5-bundle-", dir=parent
        ) as workspace:
            stage = Path(workspace) / "bundle"
            stage.mkdir(mode=0o700)
            (stage / "raw").mkdir(mode=0o700)
            raw_index, table_index = [], []
            for role, body in raw.items():
                relative = "raw/" + RAW_NAMES[role]
                (stage / relative).write_bytes(body)
                scope = (
                    "core"
                    if role in {"mt5_report", "mt5_deals", "mt5_submission"}
                    else "observations"
                )
                raw_index.append(
                    {
                        "path": relative,
                        "role": role,
                        "scope": scope,
                        "bytes": len(body),
                        "sha256": hashlib.sha256(body).hexdigest(),
                    }
                )
            for name, table in tables.items():
                target = stage / name
                pq.write_table(table, target, compression="zstd")
                table_index.append(
                    {
                        "path": name,
                        "bytes": target.stat().st_size,
                        "sha256": file_sha256(target),
                    }
                )
            meta.update(raw_files=raw_index, table_files=table_index)
            (stage / "bundle_meta.json").write_text(
                json.dumps(
                    meta, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2
                )
                + "\n",
                encoding="utf-8",
            )
            verify_external_bundle(stage)
            if destination.exists() or destination.is_symlink():
                fail("输出目录已存在")
            stage.rename(destination)
    finally:
        claim.unlink()


def convert_mt5_to_bundle(
    report_path: Path,
    deals_path: Path,
    identity_path: Path | dict,
    output_dir: Path,
    *,
    registration_path: Path | dict | None = None,
    parameter_model_path: Path | dict | None = None,
    submission_path: Path | None = None,
    account_path: Path | None = None,
    bars_path: Path | None = None,
    replay_report_path: Path | None = None,
    replay_deals_path: Path | None = None,
) -> dict:
    """读取 MT5 原件、生成规范表并原子发布通过独立验账的目录。"""
    source_paths = {
        "mt5_report": report_path,
        "mt5_deals": deals_path,
        "mt5_submission": submission_path,
        "mt5_account": account_path,
        "mt5_bars": bars_path,
        "mt5_replay_report": replay_report_path,
        "mt5_replay_deals": replay_deals_path,
    }
    if (
        (account_path is None) != (bars_path is None)
        or (replay_report_path is None) != (replay_deals_path is None)
        or (replay_report_path is not None and account_path is None)
    ):
        fail("账户与行情、重跑报告与成交分别须成对提供")
    raw = {
        role: source_file(Path(path))
        for role, path in source_paths.items()
        if path is not None
    }
    configuration, report, status, native_id = raw_packet(raw["mt5_report"])
    identity, actual, unit = identity_context(identity_path, configuration, status)
    currency_precision(configuration, report, identity["currency_decimals"])
    initial = amount(report["initial_deposit"])
    if initial <= 0 or (
        "deposit" in configuration and amount(configuration["deposit"]) != initial
    ):
        fail("原生初始资金与明确配置不一致")
    initial_value = booked(initial, unit)
    additional = amount(identity.get("commission_per_lot", 0))
    mapping = registration_model(
        identity["strategy_id"],
        configuration["mql5_program_name"],
        registration_path,
        parameter_model_path,
        identity["market"],
        identity["timeframe"],
    )
    submitted = parameters(raw.get("mt5_submission"), native_id, mapping)
    fills = safe_csv(raw["mt5_deals"], DEAL_FIELDS)
    if replay_deals_path is not None:
        replay_fills = safe_csv(raw["mt5_replay_deals"], DEAL_FIELDS)
        replay_status = reconcile_replay(
            raw["mt5_report"], raw["mt5_replay_report"], fills, replay_fills
        )
        replay_boundary = observed_boundary(replay_status, request_dates(configuration))
        if replay_boundary is not None and replay_boundary != (
            *actual,
            identity["coverage_status"],
            identity.get("termination_reason"),
        ):
            fail("补采样重跑的实际覆盖与已冻结时段不符")
        fills = replay_fills
    trades, by_day = normalize_deals(fills, report, actual, additional, unit)
    sessions, daily, positions, prices = [], None, None, None
    if account_path is not None:
        sessions, daily, positions, prices = daily_observations(
            safe_csv(raw["mt5_account"], ACCOUNT_FIELDS),
            safe_csv(raw["mt5_bars"], BAR_FIELDS),
            by_day,
            configuration,
            report,
            status,
            identity,
            actual,
            initial,
            additional,
            unit,
        )
    base = (
        "strategy_id",
        "market",
        "symbol",
        "timeframe",
        "currency",
        "currency_decimals",
        "requested_start",
        "requested_end",
        "actual_start",
        "actual_end",
        "coverage_status",
    )
    meta = {field: identity[field] for field in base}
    for field in (
        "hypothesis",
        "description",
        "termination_reason",
        "model_sha256",
        "performance",
    ):
        if identity.get(field) is not None:
            meta[field] = identity[field]
    native_metrics = report.copy()
    native_metrics["coverage_basis"] = (
        "native_observed_end"
        if observed_boundary(status, request_dates(configuration)) is not None
        else "declared_early_stop"
        if identity["coverage_status"] == "early_stop"
        else "native_requested_range"
    )
    if report.get("rel_drawdown_percent_equity") is not None:
        native_drawdown = amount(report["rel_drawdown_percent_equity"])
        if (
            report.get("max_drawdown_percent") is not None
            and amount(report["max_drawdown_percent"]) != native_drawdown
        ):
            fail("原生最大相对权益回撤与标准别名冲突")
        native_metrics["max_drawdown_percent"] = numeric(native_drawdown)
    meta.update(
        schema_version="1.0",
        engine_id="mt5",
        time_basis="server_clock",
        native_run_id=native_id,
        initial_capital=initial_value,
        parameters=submitted,
        native_metrics=native_metrics,
        cost_model={
            "execution_model": configuration["model"],
            "commission_per_lot": numeric(additional),
            "slippage_basis": "unknown_without_counterfactual_quote",
        },
        evidence_tier="reconciled_daily_equity" if daily is not None else "trades_only",
        expected_sessions=sessions,
    )
    publish_bundle(
        Path(output_dir), meta, raw, parquet_tables(trades, daily, positions, prices)
    )
    return meta


def main() -> None:
    """从命令行生成标准包，仅显示证据等级及计数。"""
    parser = argparse.ArgumentParser(description=__doc__)
    for label in ("report", "deals", "identity", "out"):
        parser.add_argument("--" + label, required=True, type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--registration", type=Path)
    source.add_argument("--parameter-model", type=Path)
    for label in ("submission", "account", "bars", "replay-report", "replay-deals"):
        parser.add_argument("--" + label, type=Path)
    args = parser.parse_args()
    try:
        result = convert_mt5_to_bundle(
            args.report,
            args.deals,
            args.identity,
            args.out,
            registration_path=args.registration,
            parameter_model_path=args.parameter_model,
            submission_path=args.submission,
            account_path=args.account,
            bars_path=args.bars,
            replay_report_path=args.replay_report,
            replay_deals_path=args.replay_deals,
        )
    except Mt5BundleInputError as error:
        parser.exit(2, str(error) + "\n")
    except (KeyError, TypeError, InvalidOperation):
        parser.exit(2, "MT5 原件或规范身份字段缺失、类型错误或数值超出处理范围。\n")
    except (ValueError, OSError, csv.Error) as error:
        # 不回显未验证的文件内容或用户本机路径。
        parser.exit(2, f"MT5 转换失败（{type(error).__name__}）。\n")
    print(
        json.dumps(
            {
                "engine_id": "mt5",
                "evidence_tier": result["evidence_tier"],
                "observed_sessions": len(result["expected_sessions"]),
            },
            ensure_ascii=False,
        )
    )


def observed_allocations(raw: bytes, equity_points: list[dict]) -> dict:
    """从已验账的原生日终快照计算实际敞口，按平仓侧报价及同日扣费后权益估值。"""
    points = {point["date"]: point for point in equity_points}
    allocations, positions, series = [], [], []
    samples = safe_csv(raw, ACCOUNT_FIELDS)
    for sample, holdings in account_snapshots(samples):
        observed = stamp(sample["time"])
        day = observed.date().isoformat()
        equity = amount(points[day]["balance"])
        symbol = sample["symbol"]
        lots_total = Decimal(0)
        value_total = Decimal(0)
        for ticket, row in holdings.items():
            lots = amount(row["signed_lots"])
            price = amount(row["bid"] if lots > 0 else row["ask"])
            value = lots * amount(row["contract_size"]) * price
            lots_total += lots
            value_total += value
            positions.append(
                dict(
                    datetime=day,
                    observed_at=observed.isoformat(),
                    position_id=ticket,
                    vt_symbol=symbol,
                    signed_lots=float(lots),
                    actual_weight=float(value / equity),
                )
            )
        series.append({"date": day, "value": float(lots_total)})
        allocations.append(
            dict(
                date=day,
                at=observed.isoformat(),
                complete=True,
                reason=None,
                weights=[{"symbol": symbol, "weight": float(value_total / equity)}],
                turnover_ratio_percent=points[day]["turnover_ratio_percent"],
            )
        )
    if not samples or [row["date"] for row in allocations] != list(points):
        raise ValueError("原生账户的持仓观察日与日终权益范围不符")
    return {
        "positions": positions,
        "observed_allocations": allocations,
        "position_series": [{"name": samples[0]["symbol"], "points": series}],
    }


if __name__ == "__main__":
    main()
