"""从冻结运行合同定位同源行情和真实日内权益，查询不执行策略或恢复工件。"""

from functools import lru_cache, partial

import pandas as pd
import pyarrow.parquet as pq

from qrs.data.query.candles import allowed_intervals, feed_candles, session_segments
from qrs.data.research.input import frozen_feed_contract
from qrs.experiment.query import mt5_review
from qrs.io import read_json, read_yaml, sha256_file
from qrs.strategy.query.market_review import (
    candle_activity,
    has_intraday_observations,
    observed_equity,
    review_symbol,
    select_instrument,
)
from qrs.strategy.query.review_models import ReviewCandles, ReviewCapabilities


def verified_run_file(query, run_id, name):
    """只读取清单登记的同一运行原件，已登记内容缺失或变化须明确失败。"""
    return verified_artifact(query.registry.get_run_path(run_id), run_id, name)


def verified_artifact(root, run_id, name):
    """按清单核验一份工件，索引构建与按页读取使用同一条校验路径。"""
    manifest = read_json(root / "manifest.json")
    if manifest["run_id"] != run_id:
        raise ValueError("复盘运行清单身份不符")
    entries = [entry for entry in manifest["files"] if entry["path"] == name]
    if not entries:
        return None
    if len(entries) != 1:
        raise ValueError("复盘工件重复登记")
    path = root / name
    if not path.is_file():
        from qrs.experiment.artifacts.lifecycle import require_artifacts

        require_artifacts(root, [name])
        raise ValueError(f"已登记复盘工件缺失: {name}")
    if (
        path.stat().st_size != entries[0]["bytes"]
        or sha256_file(path) != entries[0]["sha256"]
    ):
        raise ValueError(f"复盘工件摘要校验失败: {name}")
    return path


def _mt5_account(read, run_id):
    """只从本运行核验过的账户事实取值。"""
    path = read("backtest-facts.json")
    if not path:
        raise ValueError("MT5 运行缺少冻结事实")
    facts = read_json(path)
    if facts["run_id"] != run_id or facts["engine"]["engine_id"] != "mt5":
        raise ValueError("MT5 运行身份不符")
    return facts["account"]


def _mixed_minute_source(query, run_id, data, capabilities, capital):
    """仅读取本次运行声明的动态标的和分钟原件摘要，不执行工作区插件。"""
    from qrs.data.assets.paths import resolve_dataset

    path = verified_run_file(query, run_id, "review_universe.parquet")
    if not path:
        capabilities.reason = "跨频回放未记录实际交易范围"
        return capabilities, None
    scope = pd.read_parquet(path)
    if (
        scope.empty
        or scope.symbol.isna().any()
        or scope.symbol.duplicated().any()
        or scope.first_at.isna().any()
        or any(
            scope[k].nunique(dropna=False) != 1 or scope[k].isna().any()
            for k in ("price_adjustment", "currency", "sha256")
        )
    ):
        raise ValueError("跨频回放的标的、原件摘要或价格口径不唯一")
    first = scope.iloc[0]
    symbols = scope.symbol.tolist()
    capabilities.symbols = symbols
    capabilities.scope = "single" if len(symbols) == 1 else "portfolio"
    capabilities.instrument_id = symbols[0] if len(symbols) == 1 else None
    if not capabilities.calendar or not capabilities.timezone:
        capabilities.reason = "跨频回放没有冻结交易时钟"
        return capabilities, None
    root = resolve_dataset(
        query.settings, data["source_id"], data["dataset_id"], data["revision"]
    )
    manifest = read_json(root / "manifest.json")
    entries = [e for e in manifest["files"] if e["path"] == "one_minute_bars.parquet"]
    if (
        any(manifest[k] != data[k] for k in ("source_id", "dataset_id", "revision"))
        or len(entries) != 1
        or entries[0]["sha256"] != first.sha256
        or manifest["data_kind"] != "cross_frequency_bars"
    ):
        raise ValueError("跨频分钟原件与本次回放身份不符")
    starts = dict(zip(symbols, scope.first_at, strict=True))
    if any(
        pd.Timestamp(at).tzinfo is None
        or not pd.Timestamp(capabilities.start) <= at < pd.Timestamp(capabilities.end)
        for at in starts.values()
    ):
        raise ValueError("跨频标的起点超出回放区间")
    capabilities = capabilities.model_copy(
        update=dict(
            available=True,
            native_interval="1m",
            default_interval="5m",
            intervals=allowed_intervals("1m"),
            price_adjustment=first.price_adjustment,
            currency=first.currency,
            price_currency=first.currency,
        )
    )
    return capabilities, {
        **capabilities.model_dump(),
        "capital": capital,
        "feed_id": data["dataset_id"],
        "feed_revision": data["revision"],
        "minute_scope": {"root": root, "sha256": first.sha256, "starts": starts},
    }


@lru_cache(maxsize=128)
def _intraday_capability(path, identity, calendar, timezone):
    """仅复用已校验过原件的布尔结果。每次查询仍先核对清单及摘要。"""
    times = pq.read_table(path, columns=["at"]).column(0).to_pylist()
    return has_intraday_observations(times, calendar, timezone)


def run_review_source(query, run_id, *, check_equity=True, account_only=False):
    """由冻结声明决定单资产身份；纯收盘价或未知来源不生成 OHLC。"""
    capabilities = ReviewCapabilities(
        source_id=run_id, revision=run_id, available=False
    )
    path = verified_run_file(query, run_id, "run.yaml")
    if path is None:
        return capabilities.model_copy(
            update={"reason": "运行没有可核对的冻结行情合同"}
        ), None
    config = read_yaml(path)["resolved_config"]
    if config.get("mode") != "backtest":
        return capabilities.model_copy(update={"reason": "该运行不属于交易回测"}), None
    data = config["data"]
    symbols = data.get("symbols", [])
    capabilities.symbols = symbols
    capabilities.scope = (
        "single" if len(symbols) == 1 else "portfolio" if symbols else "unknown"
    )
    capabilities.instrument_id = symbols[0] if len(symbols) == 1 else None
    capabilities.native_interval = data.get("frequency")
    if data.get("source_id") == "external" and data.get("engine_id") == "mt5":
        read = partial(verified_run_file, query, run_id)
        account = _mt5_account(read, run_id)
        if account_only:
            return capabilities, {"mt5_account": account}
        return mt5_review.market(read, capabilities, account)
    clock = query._backtest_facts(run_id).get("activity") or {}
    capabilities.calendar = clock.get("calendar")
    capabilities.timezone = clock.get("timezone")
    if capabilities.calendar and capabilities.timezone:
        capabilities.start = pd.Timestamp(
            data["start"], tz=capabilities.timezone
        ).isoformat()
        capabilities.end = pd.Timestamp(
            data["end_exclusive"], tz=capabilities.timezone
        ).isoformat()
    if check_equity and capabilities.calendar and capabilities.timezone:
        capabilities.intraday_equity_reason = "本次运行没有真实日内权益观测"
        try:
            intraday = verified_run_file(query, run_id, "intraday_equity.parquet")
            if intraday:
                stat = intraday.stat()
                capabilities.has_intraday_equity = _intraday_capability(
                    intraday,
                    (
                        stat.st_dev,
                        stat.st_ino,
                        stat.st_size,
                        stat.st_mtime_ns,
                        stat.st_ctime_ns,
                    ),
                    capabilities.calendar,
                    capabilities.timezone,
                )
                if capabilities.has_intraday_equity:
                    capabilities.intraday_equity_reason = None
        except (ValueError, OSError) as error:
            capabilities.intraday_equity_reason = f"日内权益核验失败：{error}"
    if data["frequency"] == "mixed":
        return _mixed_minute_source(
            query, run_id, data, capabilities, config["portfolio"]["capital"]
        )
    if not symbols:
        capabilities.reason = "运行未声明可核对的交易范围"
        return capabilities, None
    if data["source_id"] != "data_feed":
        if (
            capabilities.calendar
            and data.get("price_adjustment")
            and data.get("frequency") == "1d"
            and data.get("availability_policy") == "session_close"
            and verified_run_file(query, run_id, "reference_prices.parquet")
        ):
            capabilities.available = True
            capabilities.intervals = ["1d"]
            capabilities.default_interval = "1d"
            capabilities.price_adjustment = data["price_adjustment"]
            capabilities.reason = "本次运行仅提供冻结收盘价，无法生成 K 线"
            return capabilities, {
                **capabilities.model_dump(),
                "capital": config["portfolio"]["capital"],
                "read_closes": partial(_reference_closes, query, run_id, capabilities),
            }
        capabilities.reason = "该运行缺少可核对的同源行情或价格调整口径"
        return capabilities, None
    feed = data.get("feed_id") or data["dataset_id"]
    try:
        contract, manifest = frozen_feed_contract(
            query.settings, f"{feed}@{data['revision']}", require_research=False
        )
    except (ValueError, OSError) as error:
        capabilities.reason = f"冻结行情核验失败：{error}"
        return capabilities, None
    if (
        contract.data_kind not in {"equity_bars", "crypto_bars", "futures_bars"}
        or contract.calendar == "per_record"
    ):
        capabilities.reason = "冻结来源尚未提供可核对的单资产 OHLC 会话合同"
        return capabilities, None
    intervals = allowed_intervals(contract.frequency)
    left = pd.Timestamp(data["start"], tz=contract.timezone)
    right = pd.Timestamp(data["end_exclusive"], tz=contract.timezone)
    if (
        str(data["start"]) < manifest["start"]
        or str(data["end_exclusive"]) > manifest["end_exclusive"]
    ):
        capabilities.reason = "K 线范围超出冻结行情版本"
        return capabilities, None
    capabilities = capabilities.model_copy(
        update=dict(
            available=True,
            feed_id=feed,
            feed_revision=data["revision"],
            native_interval=contract.frequency,
            default_interval=next(
                (
                    v
                    for v in [
                        config.get("strategy_parameters", {}).get("frequency"),
                        contract.frequency,
                    ]
                    if v in intervals
                ),
                contract.frequency,
            ),
            price_adjustment=contract.price_adjustment,
            intervals=intervals,
            start=left.isoformat(),
            end=right.isoformat(),
            calendar=contract.calendar,
            timezone=contract.timezone,
            currency=contract.currency if contract.currency != "per_record" else None,
            price_currency=contract.currency
            if contract.currency != "per_record"
            else None,
        )
    )
    source = {
        "availability_policy": data.get("availability_policy"),
        **capabilities.model_dump(),
        "capital": config["portfolio"]["capital"],
    }
    return capabilities, source


def _reference_closes(query, run_id, caps, instrument_id, start, end):
    """按可核对的会话收盘取运行内参考价格，缺失交易日保留断点。"""
    path = verified_run_file(query, run_id, "reference_prices.parquet")
    frame = pd.read_parquet(path, columns=["date", "vt_symbol", "close"])
    selected = frame[
        frame.vt_symbol.map(lambda v: review_symbol(v, caps.symbols)) == instrument_id
    ]
    prices = {}
    for row in selected.itertuples():
        day = str(row.date)[:10]
        if day in prices or not float("-inf") < row.close < float("inf"):
            raise ValueError("冻结收盘价日期重复或数值无效")
        prices[day] = float(row.close)
    points = []
    for session in _session_closes(caps, query._backtest_facts(run_id)):
        at = session["at"]
        if (start and pd.Timestamp(at) < pd.Timestamp(start)) or (
            end and pd.Timestamp(at) >= pd.Timestamp(end)
        ):
            continue
        day = session["session_date"]
        points.append(dict(date=day, at=at, close=prices.get(day)))
    if len(points) > 20000:
        raise ValueError("单条走势超过两万个观测，请缩短统计区间")
    return dict(
        symbol=instrument_id,
        currency=caps.price_currency or "计价币未知",
        prices=points,
    )


def run_review_candles(query, run_id, **filters):
    """用标准池真实 OHLC 绘图，活动按同一真实区间投影。"""
    capabilities, source = run_review_source(query, run_id, check_equity=False)
    if source is None or "read_closes" in source:
        raise ValueError(capabilities.reason)
    source = select_instrument(source, filters.pop("instrument_id", None))
    if capabilities.time_basis == "server_clock":
        result = mt5_review.candles(source, **filters)
    else:
        result = ReviewCandles.model_validate(
            feed_candles(query.settings, source, **filters)
        )
    result.activity = candle_activity(
        partial(query.run_activity, run_id),
        result.bars,
        run_id,
        run_id,
        source["instrument_id"],
        capabilities.symbols,
        fills_only=capabilities.time_basis == "server_clock",
    )
    return result


def run_intraday_equity(query, run_id, resolution="intraday", **filters):
    """校验实际观测与日终端点，取样只保留原观测，不创建中间净值。"""
    capabilities, source = run_review_source(
        query, run_id, check_equity=False, account_only=True
    )
    if source and "mt5_account" in source:
        read = partial(verified_run_file, query, run_id)
        return mt5_review.equity(
            read, run_id, source["mt5_account"], resolution, **filters
        )
    if not capabilities.calendar or not capabilities.timezone:
        raise ValueError("运行缺少账户交易日历或时区")
    if source is None:
        config = read_yaml(verified_run_file(query, run_id, "run.yaml"))[
            "resolved_config"
        ]
        source = {"capital": config["portfolio"]["capital"]}
    path = (
        verified_run_file(query, run_id, "intraday_equity.parquet")
        if resolution == "intraday"
        else None
    )
    frame = pd.read_parquet(path) if path is not None else pd.DataFrame()
    facts = query._backtest_facts(run_id)
    daily = _session_closes(capabilities, facts)
    return _review_path(
        query, run_id, resolution, frame, facts, daily, source, capabilities, filters
    )


def _session_closes(capabilities, facts):
    """把日终事实映射到真实会话收盘，连续市场的午夜属于前一交易日。"""
    daily = []
    if capabilities.calendar == "24/7":
        for row in facts["equity"]:
            at = pd.Timestamp(
                str(row["date"])[:10], tz=capabilities.timezone
            ) + pd.DateOffset(days=1)
            daily.append(
                dict(
                    at=at.isoformat(),
                    equity=row["balance"],
                    session_date=str(row["date"])[:10],
                )
            )
    else:
        closes = {
            day: end
            for day, _, end in session_segments(
                capabilities, capabilities.start[:10], capabilities.end[:10]
            )
        }
        for row in facts["equity"]:
            daily.append(
                dict(
                    at=closes[str(row["date"])[:10]].isoformat(),
                    equity=row["balance"],
                    session_date=str(row["date"])[:10],
                )
            )
    return daily


def _review_path(
    query, run_id, resolution, frame, facts, daily, source, capabilities, filters
):
    """按指定粒度读取账户观测，单资产数量须有独立证据。"""
    if resolution == "day":
        positions_path = (
            verified_run_file(query, run_id, "positions.parquet")
            if capabilities.scope == "single"
            else None
        )
        positions = (
            pd.read_parquet(positions_path)
            if positions_path and capabilities.scope == "single"
            else pd.DataFrame()
        )
        by_day = (
            {str(row.date)[:10]: float(row.position) for row in positions.itertuples()}
            if not positions.empty
            else {}
        )
        frame = pd.DataFrame(
            [
                {
                    **row,
                    "cash": facts["equity"][index].get("cash"),
                    "market_value": facts["equity"][index].get("market_value"),
                    "net_position": by_day.get(
                        str(facts["equity"][index]["date"])[:10]
                    ),
                }
                for index, row in enumerate(daily)
            ]
        )
    elif resolution != "intraday":
        raise ValueError("权益粒度须为 day 或 intraday")
    result = observed_equity(run_id, run_id, frame, source["capital"], daily, **filters)
    result.resolution = resolution
    if resolution == "intraday":
        from qrs.data.instruments.calendar import session_date

        for point in result.points:
            point.session_date = (
                (
                    pd.Timestamp(point.at).tz_convert(capabilities.timezone)
                    - pd.Timedelta(nanoseconds=1)
                )
                .date()
                .isoformat()
                if capabilities.calendar == "24/7"
                else session_date(
                    point.at, capabilities.calendar, capabilities.timezone
                )
            )
    return result


def run_review_positions(query, run_id, **filters):
    """逐日核对全部证券、市值和分母，仅给有时效依据的目标标注当前状态。"""
    from qrs.strategy.query.review_positions import MAX_CELLS, project_positions

    caps, source = run_review_source(
        query, run_id, check_equity=False, account_only=True
    )
    if source and "mt5_account" in source:
        return mt5_review.positions(source["mt5_account"], **filters)
    facts = query._backtest_facts(run_id)
    native = verified_run_file(query, run_id, "positions.parquet")
    if not native or not caps.calendar:
        raise ValueError("缺少可核对的逐标的实仓与会话")
    data = pd.read_parquet(
        native, columns=["date", "vt_symbol", "position", "market_value"]
    )
    expected = set(caps.symbols)
    identities = {
        key: review_symbol(key, expected) for key in data["vt_symbol"].unique()
    }
    data["symbol"] = data["vt_symbol"].map(identities)
    if data.duplicated(["date", "symbol"]).any():
        raise ValueError("实仓日期和证券身份重复")
    # 必须先从全量事实验明每日覆盖与市值，才能省去大组合中空仓的展示对象。
    groups = {str(day)[:10]: group for day, group in data.groupby("date")}
    sparse = len(data) > MAX_CELLS and len(expected) > 1 and not filters.get("at")
    if sparse:
        nonzero = data.loc[data["position"].ne(0) | data["market_value"].ne(0)]
        active = {str(day)[:10]: group for day, group in nonzero.groupby("date")}
    else:
        active = groups
    rows = []
    for session, account in zip(
        _session_closes(caps, facts), facts["equity"], strict=True
    ):
        date = session["session_date"]
        group = groups.get(date)
        equity = account["balance"]
        complete = (
            group is not None
            and equity > 0
            and len(group) == len(caps.symbols)
            and set(group["symbol"]) == expected
            and account.get("market_value") is not None
            and abs(sum(group["market_value"]) - account["market_value"]) <= 1e-6
        )
        weights = []
        if complete and date in active:
            positions = active[date]
            weights = [
                dict(
                    symbol=symbol,
                    quantity=quantity,
                    market_value=value,
                    weight=value / equity,
                )
                for symbol, quantity, value in zip(
                    positions["symbol"],
                    positions["position"],
                    positions["market_value"],
                    strict=True,
                )
            ]
        rows.append(
            dict(
                date=date,
                at=session["at"],
                complete=complete,
                reason=None if complete else "日终实仓覆盖或估值不足",
                turnover_ratio_percent=account.get("turnover_ratio_percent"),
                weights=weights,
            )
        )
    result = project_positions(rows, **filters)
    if (
        not filters.get("at")
        and caps.price_currency
        and caps.price_currency == caps.currency
        and len(caps.symbols) > 1
    ):
        path = verified_run_file(query, run_id, "trades.parquet")
        if path:
            result["turnover"] = _turnover(
                pd.read_parquet(path), caps, facts, result["rows"]
            )
    path = verified_run_file(query, run_id, "weights.parquet")
    if path:
        frame = pd.read_parquet(path)
        if {"effective_at", "expires_at"} <= set(frame):
            if frame.duplicated(["datetime", "vt_symbol"]).any():
                raise ValueError("目标仓位身份冲突")
            targets = []
            for w in frame.itertuples():
                if not (pd.notna(w.effective_at) and pd.notna(w.expires_at)):
                    continue
                if w.datetime > w.effective_at or w.effective_at >= w.expires_at:
                    raise ValueError("目标权重的生效或过期时刻无效")
                if (
                    filters.get("at")
                    and not w.datetime <= pd.Timestamp(filters["at"]) < w.expires_at
                ):
                    continue
                if not filters.get("at") and (
                    result.get("grouped") or len(frame) > 20000
                ):
                    break
                targets.append(
                    dict(
                        symbol=review_symbol(w.vt_symbol, caps.symbols),
                        known=w.datetime.isoformat(),
                        effective=w.effective_at.isoformat(),
                        expires=w.expires_at.isoformat(),
                        weight=w.target_weight,
                        quantity=w.target_position,
                    )
                )
            result["targets"] = targets
            result["targets_on_demand"] = bool(
                result.get("grouped") or len(frame) > 20000
            )
    return result


def _turnover(trades, caps, facts, rows):
    """只在逐日笔数和金额均与账户相符时开放成交额选线，合约乘数未知时不推算。"""
    from collections import defaultdict
    from math import isclose

    if trades.empty or not {"datetime", "vt_symbol", "volume", "price"} <= set(trades):
        return []
    counts = defaultdict(int)
    amounts = defaultdict(float)
    totals = defaultdict(float)
    dates = {r["date"] for r in rows}
    for fill in trades.itertuples():
        symbol = review_symbol(fill.vt_symbol, caps.symbols)
        if symbol not in caps.symbols or pd.Timestamp(fill.datetime).tzinfo is None:
            return []
        day = pd.Timestamp(fill.datetime).tz_convert(caps.timezone).date().isoformat()
        amount = abs(fill.price * fill.volume)
        amounts[day] += amount
        counts[day] += 1
        if day in dates:
            totals[symbol] += amount
    if set(counts) - {str(row["date"])[:10] for row in facts["equity"]}:
        return []
    for row in facts["equity"]:
        day = str(row["date"])[:10]
        if (
            row.get("trade_count") != counts[day]
            or row.get("turnover") is None
            or not isclose(amounts[day], row["turnover"], abs_tol=1e-6)
        ):
            return []
    return sorted(totals, key=lambda s: (-totals[s], s))[:5]


def _published_factor_lines(query, run_id, source, start, end):
    """只读取本运行明确引用且通过公式、代码、参数、输入和摘要检查的原始因子。"""
    from qrs.data.assets.contracts import DatasetRef
    from qrs.data.assets.paths import resolve_dataset
    from qrs.experiment.artifacts.factor_values import (
        FactorValuesRef,
        validate_factor_values_reference,
    )

    run = verified_run_file(query, run_id, "run.yaml")
    config = read_yaml(run)["resolved_config"]
    spec = config.get("research_specification") or {}
    lines = []
    for factor in spec.get("factors", []):
        if not factor.get("values_ref"):
            continue
        ref = FactorValuesRef.model_validate(factor["values_ref"])
        manifest = validate_factor_values_reference(
            query.settings,
            ref,
            factor["factor_id"],
            factor["parameters"],
            DatasetRef.model_validate(config["data"]),
            config["code_revision"],
            experiment=run.parents[2],
            processing=factor.get("processing"),
            pit_panel=spec.get("pit_panel"),
            auxiliary_inputs=config.get("auxiliary_fred"),
        )
        directory = resolve_dataset(
            query.settings, ref.source_id, ref.dataset_id, ref.revision
        )
        frame = pd.read_parquet(
            directory / "values.parquet",
            filters=[
                ("instrument_id", "=", source["instrument_id"]),
                (
                    "observed_at",
                    ">=",
                    pd.Timestamp(start).tz_convert("UTC").as_unit("ns"),
                ),
                (
                    "observed_at",
                    "<=",
                    pd.Timestamp(end).tz_convert("UTC").as_unit("ns"),
                ),
            ],
        )
        if len(frame) > 5000 or frame.empty:
            raise ValueError("同源因子缺少对应标的或超过五千点")
        points = []
        for item in frame.itertuples():
            if (
                item.stage != ref.stage
                or item.output_key != ref.output_key
                or item.factor_id != factor["factor_id"]
                or pd.isna(item.available_at)
                or item.available_at < item.observed_at
            ):
                raise ValueError("因子身份或可知时刻无法核对")
            points.append(
                dict(
                    at=item.observed_at.isoformat(),
                    available_at=item.available_at.isoformat(),
                    value=float(item.value) if pd.notna(item.value) else None,
                )
            )
        lines.append(
            dict(
                key=factor["factor_key"],
                name=factor["factor_key"],
                unit="factor",
                pane="subpane",
                version=ref.revision,
                code_revision=manifest["code_revision"],
                points=points,
            )
        )
    if not lines:
        raise ValueError("本次运行没有已绑定且获准展示的原始因子结果")
    return lines


def run_review_indicators(query, run_id, **filters):
    """各层单独查询，旧实验没有声明时返回空清单。"""
    from qrs.strategy.query.review_indicators import review_indicators

    caps, source = run_review_source(query, run_id, check_equity=False)
    if source and "read_closes" in source:
        raise ValueError(caps.reason)

    def frozen():
        """读取前先核验该运行的工件身份与完整性。"""
        path = verified_run_file(query, run_id, "indicator_overlays.parquet")
        if not path:
            return []
        return pd.read_parquet(path).to_dict("records")

    return review_indicators(
        query.settings,
        source,
        read_frozen=frozen,
        read_factor=partial(_published_factor_lines, query, run_id),
        **filters,
    )
