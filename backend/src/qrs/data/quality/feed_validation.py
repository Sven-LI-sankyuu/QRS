"""校验标准数据源批次的口径、主键、真实价格、交易日历与可用时间。

日线要求每个证券自身首末区间完整；分钟线保留无成交分钟的空缺，逐条核对
交易日与会话时段。获取时刻不替代历史发布时间，同键重采保留首次可用时刻。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from qrs.data.assets.feeds import DataFeedDefinition
from qrs.data.instruments.calendar import calendar_for_range


def snapshot_difference(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    required_fields: Mapping[str, Callable[[Any], Any] | None],
) -> dict[str, Any] | None:
    """比较同轮快照中已对齐的重复记录，分开报告原件差异和影响本用途的冲突。

    适配器声明必需字段及其解析方式，None 表示直接比较。缺列与显式空值
    分开处理。此处不判断分页完整性，也不参与已发布历史版本的修订。
    """
    if not required_fields:
        raise ValueError("快照核验须声明本次用途的必需字段")
    missing = required_fields.keys() - (before.keys() & after.keys())
    if missing:
        raise ValueError(f"快照缺少必需字段：{sorted(missing)}")
    absent = object()
    changed = []
    conflicts = []
    for key in sorted(before.keys() | after.keys()):
        left, right = before.get(key, absent), after.get(key, absent)
        # JSON 布尔值与数字必须分开，不能让 True == 1 绕过字段解析。
        if type(left) is type(right) and left == right:
            continue
        changed.append(key)
        if key not in required_fields:
            continue
        parse = required_fields[key]
        if parse is None or parse(left) != parse(right):
            conflicts.append(key)
    if not changed:
        return None
    return {
        "fields": changed,
        "conflicting_fields": conflicts,
        "before": {key: before[key] for key in changed if key in before},
        "after": {key: after[key] for key in changed if key in after},
    }


def validate_batch(
    definition: DataFeedDefinition,
    frame: pd.DataFrame,
    contract: dict,
    *,
    now: datetime | None = None,
    preserve_daily_gaps: bool = False,
    coverage_windows: list[dict] | None = None,
) -> pd.DataFrame:
    """严格检查整批数据，返回确定排序的新表，任何错误均阻止发布。"""
    if contract != definition.contract():
        raise ValueError(
            "FEED_CONTRACT_MISMATCH：供应商、主题、频率或时间与价格口径不一致"
        )
    required = {*definition.key_columns, "available_at"}
    if frame.empty or not required.issubset(frame.columns):
        raise ValueError(
            "FEED_INVALID_BATCH：空批次或缺少字段 "
            f"{sorted(required - set(frame.columns))}"
        )
    from qrs.data.assets.canonical_schema import coerce_ohlcv_frame

    result = coerce_ohlcv_frame(frame, definition)
    if result[list(required)].isna().any().any():
        raise ValueError("FEED_INVALID_BATCH：主键与可用时间不能为空")
    result["symbol"] = result["symbol"].astype(str)
    if result.symbol.str.strip().eq("").any():
        raise ValueError("FEED_INVALID_BATCH：证券或主体身份不能为空")
    for field in ("timestamp", "available_at"):
        values = result[field]
        if any(pd.Timestamp(value).tzinfo is None for value in values):
            raise ValueError(f"FEED_INVALID_TIME：{field} 必须含时区")
        result[field] = pd.to_datetime(values, utc=True, errors="raise")
    clock = pd.Timestamp(now or datetime.now(UTC))
    if (result.timestamp > clock).any() or (result.available_at > clock).any():
        raise ValueError("FEED_FUTURE_TIME：观察时刻或可用时刻晚于当前时间")
    if (result.available_at < result.timestamp).any():
        raise ValueError("FEED_INVALID_TIME：可用时刻早于观察时刻")
    if "currency" in result and definition.currency != "per_record":
        if (
            result.currency.isna().any()
            or not result.currency.eq(definition.currency).all()
        ):
            raise ValueError("FEED_CONTRACT_MISMATCH：记录币种与标准源定义不一致")
    if definition.currency == "per_record" and definition.data_kind in {
        "equity_bars",
        "commodity_bars",
        "benchmark_series",
    }:
        if "currency" not in result or result.currency.isna().any():
            raise ValueError("FEED_CONTRACT_MISMATCH：跨币种行情必须逐证券声明币种")
    if "bar_end" in result:
        end = pd.to_datetime(result.bar_end, utc=True, errors="raise")
        if (
            end.isna().any()
            or (end <= result.timestamp).any()
            or (end > result.available_at).any()
        ):
            raise ValueError("FEED_INVALID_TIME：行情终点或完整可用时刻不一致")
    if result.duplicated(list(definition.key_columns)).any():
        raise ValueError("FEED_DUPLICATE_KEY：同一批次的事实主键重复")
    if definition.data_kind in {
        "equity_bars",
        "commodity_bars",
        "crypto_bars",
        "index_bars",
    }:
        _validate_prices(result)
        if definition.data_kind == "crypto_bars":
            _validate_crypto_trades(result)
    elif definition.data_kind == "mark_price_bars":
        _validate_prices(result.assign(volume=0.0))
    elif definition.data_kind == "funding_rate":
        _validate_funding(result)
    elif definition.data_kind == "benchmark_series":
        if "adjclose" not in result:
            raise ValueError("FEED_INVALID_PRICE：核心基准缺少复权收盘价")
        values = result[["close", "adjclose"]].apply(pd.to_numeric, errors="raise")
        if not np.isfinite(values).all().all() or values.le(0).any().any():
            raise ValueError("FEED_INVALID_PRICE：核心基准复权收盘价无效")
    _validate_calendar(
        definition,
        result,
        preserve_daily_gaps=preserve_daily_gaps,
        coverage_windows=coverage_windows,
    )
    return result.sort_values(list(definition.key_columns)).reset_index(drop=True)


def _validate_funding(frame: pd.DataFrame) -> None:
    """费率允许负值和零。仅无结算价格的历史记录可留空标记价。"""
    if "funding_rate" not in frame:
        raise ValueError("FEED_INVALID_FUNDING：结算费率缺失")
    for field in ("funding_rate", "mark_price"):
        if field not in frame:
            continue
        raw = frame[field]
        supplied = raw.dropna() if field == "mark_price" else raw
        values = pd.to_numeric(supplied, errors="raise")
        if (
            supplied.map(lambda v: isinstance(v, (bool, np.bool_))).any()
            or values.isna().any()
            or not np.isfinite(values).all()
            or (field == "mark_price" and values.le(0).any())
        ):
            raise ValueError(f"FEED_INVALID_FUNDING：{field} 无效")
        frame[field] = pd.to_numeric(raw, errors="raise")


def _validate_crypto_trades(frame: pd.DataFrame) -> None:
    """成交额、主动买入量与笔数均为必需事实，零成交按原值保留。"""
    required = [
        "volume",
        "amt",
        "trade_count",
        "taker_base_volume",
        "taker_quote_volume",
    ]
    if not set(required).issubset(frame.columns):
        raise ValueError("FEED_INVALID_TRADES：交易行情缺少数量、金额或成交笔数")
    values = frame[required].apply(pd.to_numeric, errors="raise")
    if (
        not np.isfinite(values).all().all()
        or values.lt(0).any().any()
        or values.trade_count.mod(1).ne(0).any()
        or frame.trade_count.map(lambda value: isinstance(value, bool)).any()
    ):
        raise ValueError("FEED_INVALID_TRADES：数量和金额须有限非负，笔数须为非负整数")


def _validate_prices(frame: pd.DataFrame) -> None:
    """价格必须有限且开收在最高最低之间，成交量不得为负。"""
    required = ["open", "high", "low", "close", "volume"]
    if not set(required).issubset(frame.columns):
        raise ValueError("FEED_INVALID_PRICE：行情缺少开高低收或成交量")
    values = frame[required].apply(pd.to_numeric, errors="raise")
    bad = (
        ~np.isfinite(values).all(axis=1)
        | values[["open", "high", "low", "close"]].le(0).any(axis=1)
        | values.volume.lt(0)
        | values.high.lt(values[["open", "close", "low"]].max(axis=1))
        | values.low.gt(values[["open", "close", "high"]].min(axis=1))
    )
    if bad.any():
        invalid = values.loc[bad].copy()
        invalid["symbol"] = frame.loc[bad, "symbol"]
        invalid["date"] = frame.loc[bad, "timestamp"].dt.strftime("%Y-%m-%d")
        invalid["deviation"] = (
            pd.concat(
                [
                    invalid[["open", "close", "low"]].max(axis=1) - invalid.high,
                    invalid.low - invalid[["open", "close", "high"]].min(axis=1),
                ],
                axis=1,
            )
            .max(axis=1)
            .clip(lower=0)
            .replace(np.inf, np.nan)
        )
        dates = sorted(invalid.date.unique().tolist())
        worst = invalid.deviation.max()
        report = dict(
            count=len(invalid),
            dates=dates,
            max_deviation=float(worst) if pd.notna(worst) else None,
            samples=json.loads(
                invalid.sort_values("deviation", ascending=False)
                .head(5)
                .to_json(orient="records")
            ),
        )
        first = invalid.iloc[0]
        error = ValueError(
            f"FEED_INVALID_PRICE：{first.symbol} {first.date} "
            f"开高低收关系或数值无效，共 {len(invalid)} 条"
        )
        error.source_evidence = report
        raise error


def _validate_calendar(
    definition: DataFeedDefinition,
    frame: pd.DataFrame,
    *,
    preserve_daily_gaps: bool = False,
    coverage_windows: list[dict] | None = None,
) -> list[dict]:
    """按证券日历检查日线连续性和分钟会话，不填充任何缺失分钟。"""
    if (
        definition.calendar == "24/7"
        and definition.frequency in {"1d", "4h", "1h"}
        and definition.time_basis == "bar_start"
    ):
        from .continuous_grid import validate_continuous_bars

        validate_continuous_bars(definition, frame)
        return []
    if definition.frequency not in {"1d", "1m", "10m"}:
        return []
    gaps = []
    calendars = {}
    for symbol, group in frame.groupby("symbol", sort=False):
        calendar_name = definition.calendar
        timezone = definition.timezone
        if calendar_name == "per_record":
            if "calendar" not in group or "timezone" not in group:
                raise ValueError(
                    "FEED_INVALID_CALENDAR：跨市场批次必须逐证券声明日历和时区"
                )
            if group.calendar.nunique() != 1 or group.timezone.nunique() != 1:
                raise ValueError("FEED_INVALID_CALENDAR：同一证券的日历身份发生变化")
            calendar_name, timezone = group.calendar.iloc[0], group.timezone.iloc[0]
        days = (
            pd.DatetimeIndex(group.timestamp)
            .tz_convert(timezone)
            .tz_localize(None)
            .normalize()
        )
        if calendar_name == "24/7":
            expected = pd.date_range(days.min(), days.max(), freq="D")
        else:
            key = (calendar_name, timezone)
            if key not in calendars:
                bounds = (
                    pd.DatetimeIndex([frame.timestamp.min(), frame.timestamp.max()])
                    .tz_convert(timezone)
                    .tz_localize(None)
                )
                calendars[key] = calendar_for_range(
                    calendar_name,
                    bounds.min().normalize(),
                    bounds.max().normalize(),
                )
            calendar = calendars[key]
            expected = calendar.sessions_in_range(days.min(), days.max()).tz_localize(
                None
            )
        observed = set(days)
        if coverage_windows is not None:
            promised = {
                day
                for day in expected
                if any(
                    window["symbol"] == symbol
                    and window["start"] <= str(day.date()) < window["end_exclusive"]
                    for window in coverage_windows
                )
            }
            if observed - promised:
                raise ValueError("FEED_INVALID_COVERAGE：实际记录超出承诺窗口")
            expected = pd.DatetimeIndex(sorted(promised))
        if "calendar_exclusions" in group:
            if group.calendar_exclusions.nunique() != 1:
                raise ValueError("FEED_INVALID_CALENDAR：同证券休市声明不一致")
            expected = expected.difference(
                pd.DatetimeIndex(json.loads(group.calendar_exclusions.iloc[0]))
            )
        if observed - set(expected):
            raise ValueError(f"FEED_INVALID_CALENDAR：{symbol} 含非交易日")
        # 单日报告只承诺所取业务日的完整明细，标的可在两份报告间调出。
        if coverage_windows is None and _independent_report(definition):
            continue
        if definition.frequency == "1d" and set(expected) - observed:
            missing = sorted(str(day.date()) for day in set(expected) - observed)
            if not preserve_daily_gaps:
                raise ValueError(
                    f"FEED_MISSING_SESSIONS：{symbol} 首末交易日之间缺少 "
                    f"{len(missing)} 日"
                )
            gaps.append({"symbol": str(symbol), "missing_sessions": missing})
        if definition.frequency == "1m":
            local = group.timestamp.dt.tz_convert(timezone)
            minutes = local.dt.hour * 60 + local.dt.minute
            if (
                group.timestamp.dt.second.ne(0)
                | group.timestamp.dt.microsecond.ne(0)
                | group.timestamp.dt.nanosecond.ne(0)
            ).any():
                raise ValueError("FEED_INVALID_CALENDAR：分钟时间戳未对齐分钟")
            if definition.provider == "alpaca" and (~minutes.between(240, 1199)).any():
                raise ValueError(
                    "FEED_INVALID_CALENDAR：Alpaca 美股分钟超出盘前、常规及盘后会话"
                )
        if definition.frequency == "10m":
            from .bar_grid import intraday_bar_ends

            if calendar_name == "24/7" or "bar_end" not in group:
                raise ValueError("10分钟源要求交易所日历与完整bar_end")
            ends = intraday_bar_ends(calendar, expected)
            actual = pd.DatetimeIndex(group.bar_end)
            if (
                not actual.isin(ends).all()
                or not (
                    actual - pd.DatetimeIndex(group.timestamp)
                    == pd.Timedelta(minutes=10)
                ).all()
            ):
                raise ValueError("10分钟bar未对齐完整交易时段，或跨越午休和收盘")
    return gaps


def merge_coverage_windows(definition, parent, requested, frame):
    """保留已承诺范围并校验新增窗口，未申请的间隔保持未覆盖。"""
    if definition.frequency != "1d" or definition.calendar == "per_record":
        raise ValueError("承诺窗口目前要求单一日历日线")
    inherited = list((parent or {}).get("coverage_windows", []))
    if parent and "coverage_windows" not in parent:
        for entry in parent["partitions"]:
            for symbol, bounds in entry["symbol_ranges"].items():
                inherited.append(
                    {
                        "symbol": symbol,
                        "start": bounds["first"],
                        "end_exclusive": str(
                            pd.Timestamp(bounds["last"]).date() + pd.Timedelta(days=1)
                        ),
                    }
                )
    for window in requested:
        if set(window) != {"symbol", "start", "end_exclusive"}:
            raise ValueError("FEED_INVALID_COVERAGE：窗口字段不完整")
        if window["start"] >= window["end_exclusive"]:
            raise ValueError("FEED_INVALID_COVERAGE：窗口日期无效")
        calendar = calendar_for_range(
            definition.calendar,
            window["start"],
            pd.Timestamp(window["end_exclusive"]) - pd.Timedelta(days=1),
        )
        expected = set(
            calendar.sessions_in_range(
                window["start"],
                pd.Timestamp(window["end_exclusive"]) - pd.Timedelta(days=1),
            ).date
        )
        group = frame.loc[frame.symbol.eq(window["symbol"])]
        observed = set(group.timestamp.dt.tz_convert(definition.timezone).dt.date)
        if not expected or not expected <= observed:
            raise ValueError("FEED_MISSING_SESSIONS：批次未交付完整承诺窗口")
    windows = inherited + requested
    result = []
    for window in sorted(windows, key=lambda item: (item["symbol"], item["start"])):
        if (
            result
            and result[-1]["symbol"] == window["symbol"]
            and window["start"] <= result[-1]["end_exclusive"]
        ):
            result[-1]["end_exclusive"] = max(
                result[-1]["end_exclusive"], window["end_exclusive"]
            )
        else:
            result.append(dict(window))
    return result


def daily_calendar_gaps(
    definition: DataFeedDefinition, frame: pd.DataFrame
) -> list[dict]:
    """列出真实证券首末记录之间的缺日，不推定停牌、不补价格或扩大上市范围。"""
    return _validate_calendar(definition, frame, preserve_daily_gaps=True)


def partition_ranges(definition: DataFeedDefinition, frame: pd.DataFrame) -> dict:
    """保存每个证券的分区边界，使跨年缺日校验无需重复读取旧分区。"""
    result = {}
    for symbol, group in frame.groupby("symbol", sort=False):
        calendar = (
            group.calendar.iloc[0]
            if definition.calendar == "per_record"
            else definition.calendar
        )
        zone = (
            group.timezone.iloc[0]
            if definition.calendar == "per_record"
            else definition.timezone
        )
        days = group.timestamp.dt.tz_convert(zone).dt.date
        result[symbol] = {
            "first": str(days.min()),
            "last": str(days.max()),
            "calendar": calendar,
            "timezone": zone,
            "excluded": json.loads(group.calendar_exclusions.iloc[0])
            if "calendar_exclusions" in group
            else [],
        }
        if definition.calendar == "24/7" and definition.time_basis == "bar_start":
            result[symbol].update(
                first_bar=group.timestamp.min().isoformat(),
                last_bar=group.timestamp.max().isoformat(),
            )
    return result


def _independent_report(definition: DataFeedDefinition) -> bool:
    """按日取得的独立快照不承担跨日行情连续性。"""
    return (
        definition.data_kind == "market_snapshot"
        and definition.time_basis == "report_date"
    )


def validate_partition_boundaries(
    definition: DataFeedDefinition,
    entries: list[dict],
    *,
    preserve_daily_gaps: bool = False,
) -> list[dict]:
    """跨年新增日期仍须连续，阻止把缺失的交易日藏在两个合法分区之间。"""
    if (
        definition.calendar == "24/7"
        and definition.time_basis == "bar_start"
        and definition.frequency in {"1d", "4h", "1h"}
    ):
        from .continuous_grid import STEPS

        continuous = {}
        for entry in entries:
            for symbol, item in entry.get("symbol_ranges", {}).items():
                continuous.setdefault(symbol, []).append(item)
        for symbol, items in continuous.items():
            items = _union_ranges(items, "first_bar", "last_bar")
            for before, after in zip(items, items[1:], strict=False):
                if (
                    pd.Timestamp(after["first_bar"]) - pd.Timestamp(before["last_bar"])
                    != STEPS[definition.frequency]
                ):
                    raise ValueError(f"FEED_MISSING_BARS：{symbol} 跨分区行情不连续")
        return []
    if definition.frequency != "1d":
        return []
    gaps = []
    ranges = {}
    for entry in entries:
        for symbol, item in entry.get("symbol_ranges", {}).items():
            ranges.setdefault(symbol, []).append(item)
    for symbol, items in ranges.items():
        items = _union_ranges(items, "first", "last")
        for before, after in zip(items, items[1:], strict=False):
            if (before["calendar"], before["timezone"]) != (
                after["calendar"],
                after["timezone"],
            ):
                raise ValueError("FEED_CONTRACT_MISMATCH：证券日历或时区身份变化")
            if _independent_report(definition):
                continue
            if before["calendar"] == "24/7":
                expected = pd.date_range(before["last"], after["first"], freq="D")
            else:
                calendar = calendar_for_range(
                    before["calendar"],
                    before["last"],
                    after["first"],
                )
                expected = calendar.sessions_in_range(before["last"], after["first"])
            excluded = set(before.get("excluded", [])) | set(after.get("excluded", []))
            expected = [day for day in expected if str(day.date()) not in excluded]
            if len(expected) != 2:
                if not preserve_daily_gaps or len(expected) < 2:
                    raise ValueError(
                        f"FEED_MISSING_SESSIONS：{symbol} 跨分区交易日不连续"
                    )
                gaps.append(
                    {
                        "symbol": str(symbol),
                        "missing_sessions": [str(day.date()) for day in expected[1:-1]],
                    }
                )
    return gaps


def _union_ranges(items, first, last):
    """发布批次可以覆盖相同业务区间，日历审计检查这些已核验区间的并集。"""
    result = []
    for item in sorted(items, key=lambda row: row[first]):
        current = dict(item)
        if result and current[first] <= result[-1][last]:
            previous = result[-1]
            if (previous["calendar"], previous["timezone"]) != (
                current["calendar"],
                current["timezone"],
            ):
                raise ValueError("FEED_CONTRACT_MISMATCH：证券日历或时区身份变化")
            previous[last] = max(previous[last], current[last])
            previous["excluded"] = sorted(
                set(previous.get("excluded", [])) | set(current.get("excluded", []))
            )
        else:
            result.append(current)
    return result
