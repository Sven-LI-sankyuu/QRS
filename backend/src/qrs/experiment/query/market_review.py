"""从冻结运行合同定位同源行情和真实日内权益，查询不执行策略或恢复工件。"""

from functools import partial

import pandas as pd
import pyarrow.parquet as pq

from qrs.data.query.candles import allowed_intervals, feed_candles
from qrs.data.research.input import frozen_feed_contract, research_calendar
from qrs.io import read_json, read_yaml, sha256_file
from qrs.strategy.query.market_review import (
    candle_activity,
    has_intraday_observations,
    observed_equity,
)
from qrs.strategy.query.review_models import ReviewCandles, ReviewCapabilities


def verified_run_file(query, run_id, name):
    """只读取清单登记的同一运行原件，已登记内容缺失或变化须明确失败。"""
    root = query.registry.get_run_path(run_id)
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


def run_review_source(query, run_id):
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
    if len(symbols) != 1:
        return capabilities.model_copy(
            update={"reason": "该运行保持多资产组合视图"}
        ), None
    capabilities.instrument_id = symbols[0]
    if data["source_id"] != "data_feed":
        capabilities.reason = "该运行没有完整开高低收的同源标准行情引用"
        return capabilities, None
    feed = data.get("feed_id") or data["dataset_id"]
    contract, manifest = frozen_feed_contract(
        query.settings, f"{feed}@{data['revision']}", require_research=False
    )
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
        raise ValueError("K 线范围超出冻结行情版本")
    intraday = verified_run_file(query, run_id, "intraday_equity.parquet")
    recorded = False
    if intraday is not None:
        times = pq.read_table(intraday, columns=["at"]).column(0).to_pylist()
        recorded = has_intraday_observations(
            times, contract.calendar, contract.timezone
        )
    capabilities = capabilities.model_copy(
        update=dict(
            available=True,
            feed_id=feed,
            feed_revision=data["revision"],
            native_interval=contract.frequency,
            intervals=intervals,
            start=left.isoformat(),
            end=right.isoformat(),
            calendar=contract.calendar,
            timezone=contract.timezone,
            currency=contract.currency if contract.currency != "per_record" else None,
            price_currency=contract.currency
            if contract.currency != "per_record"
            else None,
            has_intraday_equity=recorded,
            intraday_equity_reason=None if recorded else "本次运行没有真实日内权益观测",
        )
    )
    source = {**capabilities.model_dump(), "capital": config["portfolio"]["capital"]}
    return capabilities, source


def run_review_candles(query, run_id, **filters):
    """用标准池真实 OHLC 绘图，活动按同一真实区间投影。"""
    capabilities, source = run_review_source(query, run_id)
    if source is None:
        raise ValueError(capabilities.reason)
    result = ReviewCandles.model_validate(
        feed_candles(query.settings, source, **filters)
    )
    result.activity = candle_activity(
        partial(query.run_activity, run_id), result.bars, run_id, run_id
    )
    return result


def run_intraday_equity(query, run_id, resolution="intraday", **filters):
    """校验实际观测与日终端点，取样只保留原观测，不创建中间净值。"""
    capabilities, source = run_review_source(query, run_id)
    if source is None:
        raise ValueError(capabilities.reason)
    path = verified_run_file(query, run_id, "intraday_equity.parquet")
    frame = pd.read_parquet(path) if path is not None else pd.DataFrame()
    facts = query._backtest_facts(run_id)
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
        calendar = research_calendar(
            capabilities.calendar, capabilities.start[:10], capabilities.end[:10]
        )
        for row in facts["equity"]:
            daily.append(
                dict(
                    at=calendar.session_close(str(row["date"])[:10]).isoformat(),
                    equity=row["balance"],
                    session_date=str(row["date"])[:10],
                )
            )
    if resolution == "day":
        positions_path = verified_run_file(query, run_id, "positions.parquet")
        positions = (
            pd.read_parquet(positions_path) if positions_path else pd.DataFrame()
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
