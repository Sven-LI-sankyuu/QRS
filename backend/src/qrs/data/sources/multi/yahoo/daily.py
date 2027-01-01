"""从 Yahoo Finance 严格下载美股日线并原子发布版本化快照。

流程为读取冻结 ticker 清单、逐只限速请求 Chart 接口、严格解析行情与公司行动、
保存压缩 CSV 和内容哈希，最后以内容摘要作为 Dataset revision 发布完整目录。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import shutil
import tempfile
import time
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from qrs.config import Settings
from qrs.data.assets.access import authorization_scope
from qrs.data.assets.paths import dataset_file, resolve_dataset
from qrs.data.transport.download_transport import download_session
from qrs.io import read_json

API_TEMPLATES = [
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}",
]
USER_AGENT = "Mozilla/5.0 QRS/0.1"
REQUIRED_COLUMNS = [
    "symbol",
    "date",
    "open",
    "high",
    "low",
    "close",
    "adjclose",
    "volume",
    "dividends",
    "split_numerator",
    "split_denominator",
]
DATASET_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,79}$")


class YahooHistoryRevision(RuntimeError):
    """记录供应商重叠历史的全部差异，交由独立完整版本审阅。"""

    def __init__(self, symbol: str, changes: list[dict[str, object]]) -> None:
        """保留所有差异及简短首处说明。"""
        self.symbol = symbol
        self.changes = changes
        first = changes[0]
        super().__init__(
            f"{symbol} 重叠历史被供应商修订（{len(changes)} 项），"
            f"首处 {first['date']} {first['field']}：{first['old']} → {first['new']}。"
            "请执行完整重建"
        )


class YahooPartialDailyError(RuntimeError):
    """保存未齐的日线字段和请求原文，由调用方决定是否继续等待。"""

    def __init__(self, message: str, evidence: dict[str, object]) -> None:
        """关联失败请求和原文，不使用相邻值推测目标日收盘。"""
        super().__init__(message)
        self.source_evidence = evidence


def parse_date(value: str, name: str) -> pd.Timestamp:
    """解析并严格验证 YYYY-MM-DD 日期。"""
    try:
        return pd.Timestamp(date.fromisoformat(value))
    except ValueError as exc:
        raise ValueError(f"{name} 必须是 YYYY-MM-DD，收到 {value!r}") from exc


def validate_dataset_id(dataset_id: str) -> str:
    """限制 Dataset ID 字符，避免路径逃逸和不可移植名称。"""
    if not DATASET_ID_PATTERN.fullmatch(dataset_id):
        raise ValueError("dataset_id 需为 3-80 位小写字母、数字、点、下划线或连字符")
    return dataset_id


def load_symbols(path: Path) -> list[str]:
    """读取、规范化并去重 ticker 清单。"""
    if not path.is_file():
        raise FileNotFoundError(f"股票清单不存在: {path}")
    symbols = {
        line.strip().upper()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    if not symbols:
        raise ValueError("股票清单为空")
    invalid = [
        symbol
        for symbol in symbols
        if any(char.isspace() or char in "/\\" for char in symbol)
    ]
    if invalid:
        raise ValueError(f"ticker 含空白或路径字符: {invalid}")
    return sorted(symbols)


def request_json(
    session: requests.Session,
    urls: list[str],
    params: dict[str, str | int | float],
    *,
    max_attempts: int,
    timeout: float,
) -> dict[str, object]:
    """请求 JSON，只对网络错误、限流和服务器错误做有界重试。"""
    if not urls:
        raise ValueError("Yahoo URL 列表为空")
    from qrs.data.transport.transport_policy import ProviderSession

    limits = {}
    if isinstance(session, ProviderSession):
        # 平台会话已在每次发送时执行重试，不在适配器再次循环。
        limits["max_attempts"] = max_attempts
        max_attempts = 1
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        response: requests.Response | None = None
        try:
            response = session.get(
                urls[(attempt - 1) % len(urls)],
                params=params,
                timeout=timeout,
                **limits,
            )
        except requests.RequestException as exc:
            if isinstance(session, ProviderSession):
                raise
            last_error = exc
        else:
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise RuntimeError("Yahoo 返回 200，但正文不是 JSON") from exc
                if not isinstance(payload, dict):
                    raise RuntimeError("Yahoo JSON 顶层结构不是对象")
                return payload
            body = response.text[:300].replace("\n", " ")
            last_error = RuntimeError(f"Yahoo HTTP {response.status_code}: {body}")
            if response.status_code != 429 and not 500 <= response.status_code < 600:
                raise last_error

        if attempt == max_attempts:
            break
        retry_after = 0.0
        if response is not None and response.status_code == 429:
            try:
                retry_after = float(response.headers.get("Retry-After", "0"))
            except ValueError:
                retry_after = 0.0
        delay = max(
            retry_after, min(60.0, 2 ** (attempt - 1) + random.uniform(0.0, 0.5))
        )
        time.sleep(delay)
    raise RuntimeError(
        f"Yahoo 请求在 {max_attempts} 次尝试后仍失败: {last_error}"
    ) from last_error


def _event(
    events: dict[str, object], event_name: str, timestamp: int
) -> dict[str, object] | None:
    """从 Yahoo 的时间戳映射中读取指定公司行动。"""
    section = events.get(event_name, {})
    if not isinstance(section, dict):
        raise TypeError(f"Yahoo events.{event_name} 结构异常")
    value = section.get(str(timestamp))
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError(f"Yahoo events.{event_name}[{timestamp}] 结构异常")
    return value


def _futures_target(
    frame: pd.DataFrame,
    symbol: str,
    meta: dict,
    end_epoch: int | None,
    timezone: ZoneInfo,
) -> str | None:
    """仅当合约、最新成交日和末行同属本次请求的目标日，才允许按暂缺处理。"""
    if end_epoch is None:
        return None
    last = meta.get("regularMarketTime")
    end = datetime.fromtimestamp(end_epoch, timezone)
    start = end - timedelta(days=1)
    target = start.date().isoformat()
    if (
        meta.get("symbol") != symbol
        or meta.get("instrumentType") != "FUTURE"
        or not meta.get("exchangeTimezoneName")
        or not isinstance(last, int)
        or end.time() != datetime.min.time()
        or not start.timestamp() <= last < end_epoch
        or frame.empty
        or frame.date.iloc[-1] != target
        or not frame.date.iloc[:-1].lt(target).all()
    ):
        return None
    return target


def _check_futures_tail(
    frame: pd.DataFrame,
    symbol: str,
    payload: dict,
    end_epoch: int | None,
    timezone: ZoneInfo,
) -> None:
    """整批拒绝收盘占位或下一会话重复报价，只有目标日暂缺才允许重取。"""
    meta = payload["chart"]["result"][0].get("meta", {})
    if not isinstance(meta, dict):
        raise ValueError(f"{symbol} 期货行情元数据异常")
    target = _futures_target(frame, symbol, meta, end_epoch, timezone)
    overlaps = [
        note
        for note in frame.attrs.get("normalization_notes", [])
        if "next_session_timestamp" in note
    ]
    if overlaps:
        validate_frame(frame.copy(), symbol)
        if (
            len(overlaps) != 1
            or overlaps[0]["date"] != target
            or overlaps[0]["next_session_timestamp"] != meta.get("regularMarketTime")
        ):
            raise ValueError(
                f"FEED_INVALID_PRICE：{symbol} 与下一会话重叠，日期或来源不符"
            )
        raise YahooPartialDailyError(
            f"{symbol} {target} 开高低及成交量与下一会话完全相同，整批拒收",
            {
                "symbol": symbol,
                "date": target,
                "overlap": overlaps[0],
                "broad_response": payload,
            },
        )
    if target is None:
        return
    row = frame.iloc[-1]
    zero_fields = ["open", "high", "low", "volume"]
    if (
        not row[zero_fields].eq(0).all()
        or any(
            isinstance(row[k], (bool, np.bool_))
            for k in (*zero_fields, "close", "adjclose")
        )
        or not isinstance(row.close, (float, int, np.number))
        or not np.isfinite(row.close)
        or row.close <= 0
        or row.close != row.adjclose
    ):
        return
    validate_frame(frame.iloc[:-1].copy(), symbol)
    raise YahooPartialDailyError(
        f"{symbol} {target} 仅有收盘价，开高低及成交量均为零，整批拒收",
        {
            "symbol": symbol,
            "date": target,
            "zero_fields": zero_fields,
            "broad_response": payload,
        },
    )


def parse_chart_payload(
    payload: dict[str, object],
    requested_symbol: str,
    *,
    enforce_ohlc: bool = True,
    end_epoch: int | None = None,
) -> pd.DataFrame:
    """把 Yahoo Chart JSON 严格转换为一只股票的日线表。"""
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        raise TypeError("Yahoo 响应缺少 chart")
    if chart.get("error") is not None:
        raise RuntimeError(f"Yahoo 返回业务错误: {chart['error']}")
    results = chart.get("result")
    if (
        not isinstance(results, list)
        or len(results) != 1
        or not isinstance(results[0], dict)
    ):
        raise RuntimeError("Yahoo chart.result 为空或数量异常")

    result: dict[str, Any] = results[0]
    timestamps = result.get("timestamp")
    indicators = result.get("indicators")
    if not isinstance(timestamps, list) or not timestamps:
        raise RuntimeError(f"{requested_symbol} 没有返回日线")
    if not isinstance(indicators, dict):
        raise TypeError("Yahoo 响应缺少 indicators")
    quotes = indicators.get("quote")
    adjusted = indicators.get("adjclose")
    if (
        not isinstance(quotes, list)
        or len(quotes) != 1
        or not isinstance(quotes[0], dict)
    ):
        raise RuntimeError("Yahoo quote 结构异常")
    if (
        not isinstance(adjusted, list)
        or len(adjusted) != 1
        or not isinstance(adjusted[0], dict)
    ):
        raise RuntimeError("Yahoo adjclose 结构异常")

    quote_values = quotes[0]
    fields: dict[str, object] = {
        name: quote_values.get(name)
        for name in ["open", "high", "low", "close", "volume"]
    }
    fields["adjclose"] = adjusted[0].get("adjclose")
    if any(
        not isinstance(values, list) or len(values) != len(timestamps)
        for values in fields.values()
    ):
        raise RuntimeError("Yahoo 时间戳与行情数组长度不一致")

    meta = result.get("meta", {})
    timezone_name = (
        meta.get("exchangeTimezoneName", "America/New_York")
        if isinstance(meta, dict)
        else None
    )
    try:
        exchange_timezone = ZoneInfo(str(timezone_name))
    except Exception as exc:
        raise RuntimeError(f"Yahoo 返回未知交易所时区: {timezone_name}") from exc
    events = result.get("events", {})
    if not isinstance(events, dict):
        raise TypeError("Yahoo events 结构异常")

    rows: list[dict[str, object]] = []
    for index, raw_timestamp in enumerate(timestamps):
        timestamp = int(raw_timestamp)
        dividend = _event(events, "dividends", timestamp)
        split = _event(events, "splits", timestamp)
        rows.append(
            {
                "symbol": requested_symbol,
                "date": datetime.fromtimestamp(timestamp, tz=UTC)
                .astimezone(exchange_timezone)
                .date()
                .isoformat(),
                "open": fields["open"][index],  # type: ignore[index]
                "high": fields["high"][index],  # type: ignore[index]
                "low": fields["low"][index],  # type: ignore[index]
                "close": fields["close"][index],  # type: ignore[index]
                "adjclose": fields["adjclose"][index],  # type: ignore[index]
                "volume": fields["volume"][index],  # type: ignore[index]
                "dividends": 0.0 if dividend is None else dividend.get("amount"),
                "split_numerator": 1.0 if split is None else split.get("numerator"),
                "split_denominator": 1.0 if split is None else split.get("denominator"),
            }
        )
    frame = pd.DataFrame(rows, columns=REQUIRED_COLUMNS)
    if requested_symbol.endswith("=F"):
        frame["source_timestamp"] = pd.to_datetime(timestamps, unit="s", utc=True)
        frame = normalize_yahoo_futures_daily(
            frame, requested_symbol, str(exchange_timezone)
        )
        frame = frame.drop(columns=["source_timestamp"])
        if enforce_ohlc:
            _check_futures_tail(
                frame, requested_symbol, payload, end_epoch, exchange_timezone
            )
    normalization_notes = frame.attrs.get("normalization_notes", [])
    market_columns = ["open", "high", "low", "close", "adjclose", "volume"]
    empty_market = frame[market_columns].isna().all(axis=1)
    empty_rows = frame.loc[empty_market].to_dict(orient="records")
    validated = validate_frame(
        frame.loc[~empty_market].copy(), requested_symbol, enforce_ohlc=enforce_ohlc
    )
    validated.attrs["normalization_notes"] = normalization_notes
    validated.attrs["source_empty_rows"] = empty_rows
    validated.attrs["exchange_timezone"] = str(exchange_timezone)
    return validated


def validate_frame(
    frame: pd.DataFrame, symbol: str, *, enforce_ohlc: bool = True
) -> pd.DataFrame:
    """在写盘前验证字段、主键、数值和基础价格关系。"""
    numeric = [
        column for column in REQUIRED_COLUMNS if column not in {"symbol", "date"}
    ]
    frame[numeric] = frame[numeric].apply(pd.to_numeric, errors="coerce")
    consumed = (
        REQUIRED_COLUMNS if enforce_ohlc else ["symbol", "date", "close", "adjclose"]
    )
    if frame[consumed].isna().any().any():
        missing = frame[REQUIRED_COLUMNS].isna().sum()
        raise RuntimeError(f"{symbol} 含空值: {missing[missing > 0].to_dict()}")
    frame["date"] = pd.to_datetime(frame["date"], format="%Y-%m-%d", errors="raise")
    if frame.duplicated(["symbol", "date"]).any():
        raise RuntimeError(f"{symbol} 含重复交易日")
    prices = frame[
        ["open", "high", "low", "close", "adjclose"]
        if enforce_ohlc
        else ["close", "adjclose"]
    ]
    if not np.isfinite(prices).all().all() or (prices <= 0).any().any():
        raise RuntimeError(f"FEED_INVALID_PRICE：{symbol} 含非正价格或非有限价格")
    if enforce_ohlc and not np.isfinite(frame["volume"]).all():
        raise RuntimeError(f"FEED_INVALID_PRICE：{symbol} 含非有限成交量")
    if enforce_ohlc and (frame["volume"] < 0).any():
        raise RuntimeError(f"{symbol} 含负成交量")
    invalid_ohlc = (frame["high"] < frame[["open", "close", "low"]].max(axis=1)) | (
        frame["low"] > frame[["open", "close", "high"]].min(axis=1)
    )
    if enforce_ohlc and invalid_ohlc.any():
        raise RuntimeError(f"{symbol} 含 {int(invalid_ohlc.sum())} 行非法 OHLC")
    return frame.sort_values("date").reset_index(drop=True)


def sha256_file(path: Path) -> str:
    """计算文件 SHA-256 内容摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_filename(symbol: str) -> str:
    """把 ticker 编码为不会逃逸目录的文件名。"""
    return f"{quote(symbol, safe='-_')}.csv.gz"


def _fetch_frame(
    session: requests.Session,
    symbol: str,
    start_epoch: int,
    end_epoch: int,
    *,
    max_attempts: int,
    timeout: float,
    enforce_ohlc: bool = True,
    evidence_directory: Path | None = None,
) -> pd.DataFrame:
    """请求并解析一只股票指定时间段的 Yahoo 日线。"""
    broad_params = {
        "period1": start_epoch,
        "period2": end_epoch,
        "interval": "1d",
        "events": "div,splits",
        "includeAdjustedClose": "true",
    }
    payload = request_json(
        session,
        [template.format(symbol=quote(symbol, safe="")) for template in API_TEMPLATES],
        broad_params,
        max_attempts=max_attempts,
        timeout=timeout,
    )
    if evidence_directory is not None:
        from qrs.io import write_json

        digest = hashlib.sha256(
            json.dumps(broad_params, sort_keys=True).encode()
        ).hexdigest()[:12]
        write_json(
            evidence_directory / f"{safe_filename(symbol)}.{digest}.json", payload
        )
    partial_repairs, evidence = _repair_partial_daily_payload(
        session,
        payload,
        symbol,
        broad_params,
        max_attempts=max_attempts,
        timeout=timeout,
        enforce_ohlc=enforce_ohlc,
    )
    try:
        frame = parse_chart_payload(
            payload, symbol, enforce_ohlc=enforce_ohlc, end_epoch=end_epoch
        )
    except YahooPartialDailyError as error:
        error.source_evidence["broad_request"] = broad_params
        if evidence:
            # 窄窗已按字段核对并更新内存行，取证仍须指回未修复的宽窗原文。
            error.source_evidence["broad_response"] = evidence[0]["broad_response"]
            error.source_evidence["partial_repairs"] = evidence
        raise
    empty_rows = frame.attrs.get("source_empty_rows", [])
    if not empty_rows:
        frame.attrs["repaired_daily_rows"] = partial_repairs
        frame.attrs["partial_repair_evidence"] = evidence
        return frame
    repairs = [
        _repair_empty_daily_row(
            session,
            symbol,
            source_row,
            frame,
            timezone_name=str(frame.attrs["exchange_timezone"]),
            max_attempts=max_attempts,
            timeout=timeout,
        )
        for source_row in empty_rows
    ]
    repaired = validate_frame(
        pd.concat([frame, *repairs], ignore_index=True),
        symbol,
        enforce_ohlc=enforce_ohlc,
    )
    repaired.attrs["repaired_daily_rows"] = partial_repairs + [
        {
            "date": str(source_row["date"]),
            "method": repair.attrs["repair_method"],
        }
        for source_row, repair in zip(empty_rows, repairs, strict=True)
    ]
    repaired.attrs["partial_repair_evidence"] = evidence
    repaired.attrs["hourly_repair_evidence"] = [
        repair.attrs["source_evidence"] for repair in repairs
    ]
    return repaired


def _repair_partial_daily_payload(
    session: requests.Session,
    payload: dict[str, object],
    symbol: str,
    broad_params: dict[str, str | int],
    *,
    max_attempts: int,
    timeout: float,
    enforce_ohlc: bool,
) -> tuple[list[dict[str, str]], list[dict[str, object]]]:
    """用同日窄窗原文补齐宽窗缺失的收盘，并核对其余原始字段。"""
    chart = payload.get("chart")
    results = chart.get("result") if isinstance(chart, dict) else None
    if (
        not isinstance(results, list)
        or len(results) != 1
        or not isinstance(results[0], dict)
    ):
        return [], []
    result = results[0]
    timestamps = result.get("timestamp")
    indicators = result.get("indicators")
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    adjusted = indicators.get("adjclose") if isinstance(indicators, dict) else None
    if (
        not isinstance(timestamps, list)
        or not isinstance(quotes, list)
        or len(quotes) != 1
        or not isinstance(quotes[0], dict)
        or not isinstance(adjusted, list)
        or len(adjusted) != 1
        or not isinstance(adjusted[0], dict)
    ):
        return [], []
    quote_values = quotes[0]
    adjclose = adjusted[0].get("adjclose")
    fields = {
        name: quote_values.get(name)
        for name in ("open", "high", "low", "close", "volume")
    }
    if (
        not isinstance(adjclose, list)
        or any(
            not isinstance(values, list) or len(values) != len(timestamps)
            for values in fields.values()
        )
        or len(adjclose) != len(timestamps)
    ):
        return [], []
    meta = result.get("meta")
    timezone_name = meta.get("exchangeTimezoneName") if isinstance(meta, dict) else None
    try:
        timezone = ZoneInfo(str(timezone_name))
    except Exception:
        return [], []
    repairs: list[dict[str, str]] = []
    evidence: list[dict[str, object]] = []
    broad_original = deepcopy(payload)
    for index, raw_timestamp in enumerate(timestamps):
        missing = [
            name
            for name, values in {**fields, "adjclose": adjclose}.items()
            if values[index] is None
        ]
        if not missing or any(name not in {"close", "adjclose"} for name in missing):
            continue
        target = (
            datetime.fromtimestamp(int(raw_timestamp), tz=UTC)
            .astimezone(timezone)
            .date()
        )
        start = datetime.combine(target, datetime.min.time(), tzinfo=timezone)
        end = start + timedelta(days=1)
        narrow_params = {
            "period1": int(start.timestamp()),
            "period2": int(end.timestamp()),
            "interval": "1d",
            "events": "div,splits",
            "includeAdjustedClose": "true",
        }
        record: dict[str, object] = {
            "symbol": symbol,
            "date": target.isoformat(),
            "missing_fields": missing,
            "url_templates": API_TEMPLATES,
            "broad_request": broad_params,
            "broad_response": broad_original,
            "narrow_request": narrow_params,
        }
        try:
            narrow_payload = request_json(
                session,
                [
                    template.format(symbol=quote(symbol, safe=""))
                    for template in API_TEMPLATES
                ],
                narrow_params,
                max_attempts=max_attempts,
                timeout=timeout,
            )
        except (RuntimeError, requests.RequestException) as exc:
            raise YahooPartialDailyError(
                f"{symbol} {target} 获取单日收盘失败: {exc}", record
            ) from exc
        record["narrow_response"] = narrow_payload
        try:
            narrow = parse_chart_payload(
                narrow_payload, symbol, enforce_ohlc=enforce_ohlc
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            raise YahooPartialDailyError(
                f"{symbol} {target} 单日收盘修复失败，宽窗缺少字段 "
                f"{', '.join(missing)}: {exc}",
                record,
            ) from exc
        selected = narrow.loc[narrow["date"].dt.date.eq(target)]
        if len(selected) != 1 or len(narrow) != 1:
            raise YahooPartialDailyError(
                f"{symbol} {target} 单日收盘修复没有唯一同日行情", record
            )
        row = selected.iloc[0]
        for name, values in {**fields, "adjclose": adjclose}.items():
            old = values[index]
            if old is not None and float(old) != float(row[name]):
                raise YahooPartialDailyError(
                    f"{symbol} {target} 单日收盘与宽窗 {name} 不一致", record
                )
        for name in missing:
            values = adjclose if name == "adjclose" else fields[name]
            values[index] = float(row[name])
        repair = {
            "date": target.isoformat(),
            "method": "yahoo_same_day_chart_close",
            "period1": str(narrow_params["period1"]),
            "period2": str(narrow_params["period2"]),
        }
        repairs.append(repair)
        record["method"] = repair["method"]
        evidence.append(record)
    return repairs, evidence


def _repair_empty_daily_row(
    session: requests.Session,
    symbol: str,
    source_row: dict[str, object],
    daily_frame: pd.DataFrame,
    *,
    timezone_name: str,
    max_attempts: int,
    timeout: float,
) -> pd.DataFrame:
    """以同源小时线修复全空日线；加密资产必须覆盖完整 UTC 自然日。"""
    target = date.fromisoformat(str(source_row["date"]))
    timezone = ZoneInfo(timezone_name)
    start = datetime.combine(target, datetime.min.time(), tzinfo=timezone)
    end = start + timedelta(days=1)
    params = {
        "period1": int(start.timestamp()),
        "period2": int(end.timestamp()),
        "interval": "1h",
        "events": "div,splits",
        "includeAdjustedClose": "true",
    }
    payload = request_json(
        session,
        [template.format(symbol=quote(symbol, safe="")) for template in API_TEMPLATES],
        params,
        max_attempts=max_attempts,
        timeout=timeout,
    )
    chart = payload.get("chart")
    results = chart.get("result") if isinstance(chart, dict) else None
    if not isinstance(results, list) or len(results) != 1:
        raise RuntimeError(f"{symbol} {target} 无法取得小时线修复数据")
    result = results[0]
    timestamps = result.get("timestamp") if isinstance(result, dict) else None
    indicators = result.get("indicators") if isinstance(result, dict) else None
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    if (
        not isinstance(timestamps, list)
        or not isinstance(quotes, list)
        or len(quotes) != 1
        or not isinstance(quotes[0], dict)
    ):
        raise RuntimeError(f"{symbol} {target} 小时线结构异常")
    meta = result.get("meta", {})
    if (
        meta.get("symbol") != symbol
        or meta.get("exchangeTimezoneName") != timezone_name
    ):
        raise RuntimeError(f"{symbol} {target} 小时线证券身份或时区不一致")
    crypto = meta.get("instrumentType") == "CRYPTOCURRENCY"
    if crypto and timezone_name != "UTC":
        raise RuntimeError(f"{symbol} {target} 全天交易日线必须使用 UTC")
    quote_values = quotes[0]
    names = ["open", "high", "low", "close", "volume"]
    if any(
        not isinstance(quote_values.get(name), list)
        or len(quote_values[name]) != len(timestamps)
        for name in names
    ):
        raise RuntimeError(f"{symbol} {target} 小时线行情数组长度不一致")
    hourly_rows: list[dict[str, float]] = []
    selected_timestamps: list[int] = []
    for index, raw_timestamp in enumerate(timestamps):
        moment = datetime.fromtimestamp(int(raw_timestamp), tz=UTC).astimezone(timezone)
        if moment.date() != target or (not crypto and not 9 <= moment.hour < 16):
            continue
        values = {
            name: quote_values.get(name, [None] * len(timestamps))[index]
            for name in ["open", "high", "low", "close", "volume"]
        }
        if any(value is None for value in values.values()):
            raise RuntimeError(f"{symbol} {target} 小时线含空值")
        hourly_rows.append({name: float(value) for name, value in values.items()})
        selected_timestamps.append(int(raw_timestamp))
    if not hourly_rows:
        raise RuntimeError(f"{symbol} {target} 没有常规时段小时线")
    if crypto:
        required_timestamps = list(
            range(int(start.timestamp()), int(end.timestamp()), 3600)
        )
        if selected_timestamps != required_timestamps:
            raise RuntimeError(f"{symbol} {target} 全天小时线未完整覆盖 24 小时")
        prices = pd.DataFrame(hourly_rows)
        if (
            not np.isfinite(prices.to_numpy()).all()
            or prices[["open", "high", "low", "close"]].le(0).any().any()
            or prices.volume.lt(0).any()
            or prices.high.lt(prices[["open", "low", "close"]].max(axis=1)).any()
            or prices.low.gt(prices[["open", "high", "close"]].min(axis=1)).any()
        ):
            raise RuntimeError(f"{symbol} {target} 全天小时线含非法价格或成交量")

    factors = daily_frame.assign(
        distance=(daily_frame["date"] - pd.Timestamp(target)).abs(),
        factor=daily_frame["adjclose"] / daily_frame["close"],
    ).sort_values(["distance", "date"])
    if factors.empty or float(factors.iloc[0]["factor"]) <= 0:
        raise RuntimeError(f"{symbol} {target} 无法推定复权因子")
    factor = float(factors.iloc[0]["factor"])
    if crypto and (
        not factors.factor.eq(1.0).all()
        or source_row["dividends"] != 0
        or source_row["split_numerator"] != 1
        or source_row["split_denominator"] != 1
    ):
        raise RuntimeError(f"{symbol} {target} 全天资产复权口径不一致")
    repaired = pd.DataFrame(
        [
            {
                "symbol": symbol,
                "date": target.isoformat(),
                "open": hourly_rows[0]["open"],
                "high": max(row["high"] for row in hourly_rows),
                "low": min(row["low"] for row in hourly_rows),
                "close": hourly_rows[-1]["close"],
                "adjclose": hourly_rows[-1]["close"] * factor,
                "volume": sum(row["volume"] for row in hourly_rows),
                "dividends": source_row["dividends"],
                "split_numerator": source_row["split_numerator"],
                "split_denominator": source_row["split_denominator"],
            }
        ],
        columns=REQUIRED_COLUMNS,
    )
    repaired.attrs["repair_method"] = (
        "yahoo_1h_full_day_aggregation"
        if crypto
        else "yahoo_1h_regular_session_aggregation"
    )
    repaired.attrs["source_evidence"] = {
        "symbol": symbol,
        "date": target.isoformat(),
        "method": repaired.attrs["repair_method"],
        "request": params,
        "response": payload,
        "selected_timestamps": selected_timestamps,
    }
    return repaired


def _revision(payload: dict[str, object]) -> str:
    """根据请求、股票清单和文件内容生成稳定 revision。"""
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def verify_manifest_revision(manifest: dict[str, object]) -> bool:
    """复核三个正式发行入口的内容版本，其他旧格式交由审计摘要证明。"""
    mode = manifest.get("update_mode")
    common = (
        "source_id",
        "dataset_id",
        "source_adapter",
        "request",
        "symbols",
        "files",
    )
    if mode == "initial_full_download":
        fields = common
    elif mode == "incremental_overlap_reconciliation":
        fields = (*common, "parent_revision", "update_mode", "overlap_days")
    elif mode == "derived_symbol_subset":
        fields = (*common, "parent_dataset_id", "parent_revision", "subset_reason")
    else:
        return False
    if _revision({key: manifest[key] for key in fields}) != manifest["revision"]:
        raise ValueError("Yahoo manifest 内容与冻结 revision 不匹配")
    return True


def audited_yahoo_manifest(
    path: Path, dataset_id: str, revision: str
) -> dict[str, Any]:
    """核对 Yahoo 的冻结身份和经过审计的清单内容。"""
    quality_path = path / "quality_report.json"
    report = read_json(quality_path)
    if report["status"] != "passed":
        raise RuntimeError(f"Dataset 质量审计未通过: {quality_path}")
    manifest_bytes = (path / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    for key, expected in {
        "source_id": "yahoo_finance",
        "dataset_id": dataset_id,
        "revision": revision,
    }.items():
        if manifest.get(key) != expected or (
            (key != "source_id" or key in report) and report.get(key) != expected
        ):
            raise ValueError(f"Yahoo Dataset {key} 与合同或审计身份不一致")
    original_revision = verify_manifest_revision(manifest)
    audit_digest = report.get("manifest_sha256")
    if audit_digest is None:
        if not original_revision:
            raise ValueError(f"Yahoo 旧版本缺少可验证的内容身份，请重新审计: {path}")
    elif hashlib.sha256(manifest_bytes).hexdigest() != audit_digest:
        raise ValueError(f"Yahoo manifest 与质量审计 SHA-256 不一致: {path}")
    return manifest


def read_yahoo_csv(root: Path, entry: dict[str, Any]) -> pd.DataFrame:
    """从核验摘要的同一批压缩字节解析行情，避免先验后换。"""
    file = dataset_file(root, entry["file"])
    content = file.read_bytes()
    if hashlib.sha256(content).hexdigest() != entry["sha256"]:
        raise ValueError(f"Yahoo 行情文件 SHA-256 不匹配: {file}")
    return pd.read_csv(
        BytesIO(content),
        compression="gzip" if file.suffix == ".gz" else None,
        parse_dates=["date"],
    )


def download_yahoo_dataset(
    settings: Settings,
    *,
    dataset_id: str,
    symbols_path: Path,
    start: str,
    end_exclusive: str,
    request_interval: float = 0.8,
    max_attempts: int = 6,
    timeout: float = 30.0,
) -> tuple[Path, dict[str, object]]:
    """下载全部股票，并在全部成功后原子发布快照 revision。"""
    validate_dataset_id(dataset_id)
    start_date = parse_date(start, "start")
    end_date = parse_date(end_exclusive, "end_exclusive")
    if end_date <= start_date:
        raise ValueError("end_exclusive 必须晚于 start")
    if request_interval < 0 or max_attempts < 1 or timeout <= 0:
        raise ValueError("请求间隔、尝试次数或超时参数非法")
    symbols = load_symbols(symbols_path)
    dataset_root = (
        settings.data_sources_root
        / "yahoo_finance"
        / "datasets"
        / dataset_id
        / "revisions"
    )
    dataset_root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".download-", dir=dataset_root))

    session = download_session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    start_epoch = int(start_date.tz_localize("America/New_York").timestamp())
    end_epoch = int(end_date.tz_localize("America/New_York").timestamp())
    entries: list[dict[str, object]] = []
    try:
        raw_dir = temporary / "raw"
        raw_dir.mkdir()
        (temporary / "symbols.txt").write_text(
            "".join(f"{symbol}\n" for symbol in symbols), encoding="utf-8"
        )
        for position, symbol in enumerate(symbols, start=1):
            frame = _fetch_frame(
                session,
                symbol,
                start_epoch,
                end_epoch,
                max_attempts=max_attempts,
                timeout=timeout,
            )
            path = raw_dir / safe_filename(symbol)
            frame.to_csv(
                path,
                index=False,
                date_format="%Y-%m-%d",
                compression={"method": "gzip", "compresslevel": 6, "mtime": 0},
            )
            entries.append(
                {
                    "symbol": symbol,
                    "file": str(path.relative_to(temporary)),
                    "rows": len(frame),
                    "first_date": frame["date"].min().date().isoformat(),
                    "last_date": frame["date"].max().date().isoformat(),
                    "sha256": sha256_file(path),
                    "repairs": frame.attrs.get("repaired_daily_rows", []),
                }
            )
            print(
                f"[{position}/{len(symbols)}] {symbol}: {len(frame)} rows", flush=True
            )
            if position < len(symbols):
                time.sleep(request_interval)

        identity: dict[str, object] = {
            "source_id": "yahoo_finance",
            "dataset_id": dataset_id,
            "source_adapter": "yahoo_chart_v8",
            "request": {
                "start_inclusive": start,
                "end_exclusive": end_exclusive,
                "interval": "1d",
                "events": "div,splits",
            },
            "symbols": symbols,
            "files": entries,
        }
        identity["authorization_scope"] = authorization_scope(
            settings, f"native:yahoo_finance/{dataset_id}"
        )
        revision = _revision(identity)
        final = dataset_root / revision
        if final.exists():
            raise FileExistsError(f"相同 Dataset revision 已存在，拒绝覆盖: {final}")
        manifest = {
            "schema_version": "1.0",
            **identity,
            "revision": revision,
            "created_at": datetime.now(UTC).isoformat(),
            "symbol_count": len(symbols),
            "quality_status": "pending",
            "parent_revision": None,
            "update_mode": "initial_full_download",
        }
        (temporary / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        temporary.rename(final)
        return final, manifest
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def _validate_overlap(
    symbol: str,
    old_overlap: pd.DataFrame,
    refreshed: pd.DataFrame,
    *,
    allow_volume_revision: bool = False,
) -> float:
    """核对重叠区原始行情，并返回旧复权收盘的衔接倍率。"""
    overlapping = refreshed.loc[refreshed["date"].le(old_overlap["date"].max())]
    previous_dates = set(old_overlap["date"])
    current_dates = set(overlapping["date"])
    changes: list[dict[str, object]] = [
        {
            "date": pd.Timestamp(day).date().isoformat(),
            "field": "observation_present",
            "old": day in previous_dates,
            "new": day in current_dates,
        }
        for day in sorted(previous_dates ^ current_dates)
    ]
    joined = old_overlap.merge(
        refreshed,
        on=["symbol", "date"],
        suffixes=("_old", "_new"),
        how="inner",
    )
    if joined.empty and not changes:
        raise RuntimeError(f"{symbol} 增量窗口与基础 revision 没有重叠交易日")
    for column in (
        "open",
        "high",
        "low",
        "close",
        "volume",
        "dividends",
        "split_numerator",
        "split_denominator",
    ):
        if column == "volume" and allow_volume_revision:
            continue
        changed = ~np.isclose(
            joined[f"{column}_old"], joined[f"{column}_new"], rtol=1e-8, atol=1e-8
        )
        changes.extend(
            {
                "date": pd.Timestamp(row["date"]).date().isoformat(),
                "field": column,
                "old": float(row[f"{column}_old"]),
                "new": float(row[f"{column}_new"]),
            }
            for row in joined.loc[changed].sort_values("date").to_dict("records")
        )
    if changes:
        raise YahooHistoryRevision(symbol, changes)
    first = joined.iloc[0]
    old_factor = float(first["adjclose_old"]) / float(first["close_old"])
    new_factor = float(first["adjclose_new"]) / float(first["close_new"])
    if old_factor <= 0 or new_factor <= 0:
        raise RuntimeError(f"{symbol} 复权因子无法衔接")
    multiplier = new_factor / old_factor
    ratios = joined["adjclose_new"] / joined["adjclose_old"]
    changed = ~np.isclose(ratios, multiplier, rtol=1e-6, atol=1e-8)
    if changed.any():
        raise YahooHistoryRevision(
            symbol,
            [
                {
                    "date": pd.Timestamp(row["date"]).date().isoformat(),
                    "field": "adjclose_after_scale_reconciliation",
                    "old": float(row["adjclose_old"]) * multiplier,
                    "new": float(row["adjclose_new"]),
                }
                for row in joined.loc[changed].sort_values("date").to_dict("records")
            ],
        )
    return multiplier


def update_yahoo_dataset(
    settings: Settings,
    *,
    dataset_id: str,
    base_revision: str,
    end_exclusive: str,
    overlap_days: int = 45,
    request_interval: float = 0.8,
    max_attempts: int = 6,
    timeout: float = 30.0,
) -> tuple[Path, dict[str, object]]:
    """用重叠窗口校验并追加新日线，发布带父 revision 的不可变快照。"""
    validate_dataset_id(dataset_id)
    revisions_root = (
        settings.data_sources_root
        / "yahoo_finance"
        / "datasets"
        / dataset_id
        / "revisions"
    )
    base_path = resolve_dataset(settings, "yahoo_finance", dataset_id, base_revision)
    base_manifest = audited_yahoo_manifest(base_path, dataset_id, base_revision)

    start = parse_date(base_manifest["request"]["start_inclusive"], "start")
    old_end = parse_date(base_manifest["request"]["end_exclusive"], "old_end")
    new_end = parse_date(end_exclusive, "end_exclusive")
    if new_end <= old_end:
        raise ValueError("增量 end_exclusive 必须晚于基础 revision")
    if overlap_days < 7 or request_interval < 0 or max_attempts < 1 or timeout <= 0:
        raise ValueError("增量更新参数非法")
    overlap_start = max(start, old_end - pd.Timedelta(days=overlap_days))
    start_epoch = int(overlap_start.tz_localize("America/New_York").timestamp())
    end_epoch = int(new_end.tz_localize("America/New_York").timestamp())
    symbols = [str(symbol) for symbol in base_manifest["symbols"]]
    entries_by_symbol = {
        str(entry["symbol"]): entry for entry in base_manifest["files"]
    }
    temporary = Path(tempfile.mkdtemp(prefix=".update-", dir=revisions_root))
    session = download_session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    entries: list[dict[str, object]] = []
    try:
        raw_dir = temporary / "raw"
        raw_dir.mkdir()
        (temporary / "symbols.txt").write_text(
            "".join(f"{symbol}\n" for symbol in symbols), encoding="utf-8"
        )
        for position, symbol in enumerate(symbols, start=1):
            old = read_yahoo_csv(base_path, entries_by_symbol[symbol])
            refreshed = _fetch_frame(
                session,
                symbol,
                start_epoch,
                end_epoch,
                max_attempts=max_attempts,
                timeout=timeout,
            )
            old_overlap = old.loc[old["date"] >= overlap_start].copy()
            try:
                multiplier = _validate_overlap(symbol, old_overlap, refreshed)
            except YahooHistoryRevision as exc:
                evidence = temporary / "history-revision"
                evidence.mkdir()
                old_overlap.to_csv(evidence / "parent.csv", index=False)
                refreshed.to_csv(evidence / "returned.csv", index=False)
                (evidence / "changes.json").write_text(
                    json.dumps(
                        {
                            "source_id": "yahoo_finance",
                            "dataset_id": dataset_id,
                            "parent_revision": base_revision,
                            "parent_manifest_sha256": sha256_file(
                                base_path / "manifest.json"
                            ),
                            "end_exclusive": end_exclusive,
                            "symbol": exc.symbol,
                            "changes": exc.changes,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                raise
            prefix = old.loc[old["date"] < overlap_start].copy()
            prefix["adjclose"] = prefix["adjclose"] * multiplier
            combined = pd.concat([prefix, refreshed], ignore_index=True)
            combined = combined.drop_duplicates(["symbol", "date"], keep="last")
            combined = validate_frame(combined, symbol)
            output = raw_dir / safe_filename(symbol)
            combined.to_csv(
                output,
                index=False,
                date_format="%Y-%m-%d",
                compression={"method": "gzip", "compresslevel": 6, "mtime": 0},
            )
            entries.append(
                {
                    "symbol": symbol,
                    "file": str(output.relative_to(temporary)),
                    "rows": len(combined),
                    "first_date": combined["date"].min().date().isoformat(),
                    "last_date": combined["date"].max().date().isoformat(),
                    "sha256": sha256_file(output),
                    "repairs": refreshed.attrs.get("repaired_daily_rows", []),
                }
            )
            print(
                f"[{position}/{len(symbols)}] {symbol}: {len(combined)} rows",
                flush=True,
            )
            if position < len(symbols):
                time.sleep(request_interval)

        identity: dict[str, object] = {
            "source_id": "yahoo_finance",
            "dataset_id": dataset_id,
            "source_adapter": "yahoo_chart_v8",
            "request": {
                "start_inclusive": start.date().isoformat(),
                "end_exclusive": end_exclusive,
                "interval": "1d",
                "events": "div,splits",
            },
            "symbols": symbols,
            "files": entries,
            "parent_revision": base_revision,
            "update_mode": "incremental_overlap_reconciliation",
            "overlap_days": overlap_days,
        }
        identity["authorization_scope"] = authorization_scope(
            settings, f"native:yahoo_finance/{dataset_id}"
        )
        revision = _revision(identity)
        final = revisions_root / revision
        if final.exists():
            raise FileExistsError(f"相同 Dataset revision 已存在: {final}")
        manifest = {
            "schema_version": "1.0",
            **identity,
            "revision": revision,
            "created_at": datetime.now(UTC).isoformat(),
            "symbol_count": len(symbols),
            "quality_status": "pending",
        }
        (temporary / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        temporary.rename(final)
        return final, manifest
    except YahooHistoryRevision as exc:
        archive_root = revisions_root.parent / "failed_updates"
        archive_root.mkdir(exist_ok=True)
        archive = archive_root / temporary.name.lstrip(".")
        temporary.rename(archive)
        exc.evidence_path = str(archive)
        raise
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    finally:
        session.close()


def derive_yahoo_subset(
    settings: Settings,
    *,
    dataset_id: str,
    base_dataset_id: str,
    base_revision: str,
    symbols_path: Path | None,
    exclude_symbols: list[str],
    reason: str,
) -> tuple[Path, dict[str, object]]:
    """从已审计父 revision 原样复制选定标的并发布新 Dataset。"""
    validate_dataset_id(dataset_id)
    validate_dataset_id(base_dataset_id)
    base = resolve_dataset(settings, "yahoo_finance", base_dataset_id, base_revision)
    base_manifest = audited_yahoo_manifest(base, base_dataset_id, base_revision)
    entries = {str(item["symbol"]): item for item in base_manifest["files"]}
    if symbols_path is not None:
        symbols = load_symbols(symbols_path)
    else:
        excluded = {symbol.upper() for symbol in exclude_symbols}
        unknown_excluded = sorted(excluded - set(entries))
        if unknown_excluded:
            raise ValueError(f"父 Dataset 不含待排除标的: {unknown_excluded}")
        symbols = sorted(set(entries) - excluded)
    missing = sorted(set(symbols) - set(entries))
    if missing:
        raise ValueError(f"父 Dataset 缺少子集标的: {missing}")
    root = (
        settings.data_sources_root
        / "yahoo_finance"
        / "datasets"
        / dataset_id
        / "revisions"
    )
    root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".subset-", dir=root))
    try:
        raw = temporary / "raw"
        raw.mkdir()
        selected_entries: list[dict[str, object]] = []
        for symbol in symbols:
            entry = dict(entries[symbol])
            source = dataset_file(base, str(entry["file"]))
            target = raw / source.name
            shutil.copy2(source, target)
            if sha256_file(target) != entry["sha256"]:
                raise RuntimeError(f"子集复制后哈希不一致: {symbol}")
            entry["file"] = str(target.relative_to(temporary))
            selected_entries.append(entry)
        (temporary / "symbols.txt").write_text(
            "".join(f"{symbol}\n" for symbol in symbols), encoding="utf-8"
        )
        identity: dict[str, object] = {
            "source_id": "yahoo_finance",
            "dataset_id": dataset_id,
            "source_adapter": base_manifest["source_adapter"],
            "request": base_manifest["request"],
            "symbols": symbols,
            "files": selected_entries,
            "parent_dataset_id": base_dataset_id,
            "parent_revision": base_revision,
            "subset_reason": reason,
        }
        identity["authorization_scope"] = authorization_scope(
            settings, f"native:yahoo_finance/{dataset_id}"
        )
        revision = _revision(identity)
        final = root / revision
        if final.exists():
            raise FileExistsError(f"相同 Dataset revision 已存在: {final}")
        manifest = {
            "schema_version": "1.0",
            **identity,
            "revision": revision,
            "created_at": datetime.now(UTC).isoformat(),
            "symbol_count": len(symbols),
            "quality_status": "pending",
            "update_mode": "derived_symbol_subset",
        }
        (temporary / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        temporary.rename(final)
        return final, manifest
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def normalize_yahoo_futures_daily(
    frame: pd.DataFrame, symbol: str, timezone: str
) -> pd.DataFrame:
    """仅按明确结算边界去除下一会话心跳，两个已收盘冲突行保持失败。

    原始时间戳不可缺失；CMES 已公布的当日收盘之后的心跳属于下一会话。
    若供应商显式提供 is_final，则只保留唯一结算行并审计其余未结算行。
    """
    import exchange_calendars as xcals

    if not symbol.endswith("=F"):
        raise ValueError("结算归一化只接受 Yahoo 连续期货")
    result = frame.copy()
    notes = []
    drop = []
    if not result.date.duplicated().any():
        return result
    if "source_timestamp" not in result:
        raise ValueError(f"{symbol} 重复交易日缺少原始时间戳，拒绝猜测")
    calendar = xcals.get_calendar(
        "CMES",
        start=pd.Timestamp(result.date.min()) - pd.Timedelta(days=7),
        end=pd.Timestamp(result.date.max()) + pd.Timedelta(days=7),
    )
    for day, group in result.groupby("date"):
        if len(group) == 1:
            continue
        if "is_final" in group:
            settled = group.loc[group.is_final.eq(True)]
            transient = group.loc[group.is_final.eq(False)]
        else:
            closed = calendar.session_close(pd.Timestamp(day))
            stamps = pd.to_datetime(group.source_timestamp, utc=True)
            settled = group.loc[stamps.lt(closed)]
            transient = group.loc[stamps.ge(closed)]
        if len(settled) != 1 or len(transient) != len(group) - 1:
            raise ValueError(f"{symbol} {day} 两条已收盘记录冲突或结算证据不足")
        for index, row in transient.iterrows():
            drop.append(index)
            notes.append(
                {
                    "symbol": symbol,
                    "date": str(day),
                    "timezone": timezone,
                    "reason": "unsettled_or_next_session_overlap",
                    "kept_timestamp": str(settled.source_timestamp.iloc[0]),
                    "removed_record": {key: str(value) for key, value in row.items()},
                }
            )
            # 零点日标可能复制下一会话的价量，单日再查收盘也会读到同一份报价。
            fields = ["open", "high", "low", "volume"]
            if (
                "is_final" not in group
                and set(fields).issubset(group)
                and isinstance(row.volume, (int, float, np.number))
                and row.volume > 0
                and settled.iloc[0][fields].eq(row[fields]).all()
                and stamps.loc[index]
                >= calendar.session_open(calendar.next_session(day))
            ):
                notes[-1]["next_session_timestamp"] = int(stamps.loc[index].timestamp())
    result = result.drop(index=drop).reset_index(drop=True)
    result.attrs["normalization_notes"] = notes
    return result
