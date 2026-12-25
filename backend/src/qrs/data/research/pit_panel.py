"""统一读取冻结行情、财务、行业与历史成员，所有表受同一决策时刻约束。

底层版本与分区核验复用 feed_read；SEC 原始快照复用已有财务与行业读取器。
未知历史可用时间保持缺失，禁止把本次下载时间倒填为历史可知时间。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.config import Settings
from qrs.data.assets.feed_evidence import read_operation
from qrs.data.assets.feed_index import feed_version
from qrs.data.instruments.calendar import calendar_for_range
from qrs.data.research.input import frozen_feed_contract
from qrs.data.universe.pit import (
    MASSIVE_REVISION_LIMIT,
    delisting_events,
    load_universe,
    membership_mask,
)
from qrs.io import read_json


class PITPanelRequest(BaseModel):
    """显式冻结各输入身份，决策时刻默认使用交易所实际收盘后一秒。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    price_feed: str
    universe: str | None = None
    symbols: list[str] | None = Field(
        default=None,
        min_length=1,
        description="显式固定研究标的，与历史成员版本互斥；不代表历史成员时点已核验。",
    )
    availability_policy: Literal["reported_at", "session_close"] = Field(
        default="reported_at",
        description="reported_at保留记录的可用时间，session_close显式假设完整日线收盘可用并保留原始时间。",
    )
    start: str
    end_exclusive: str
    financial_feed: str | None = None
    margin_feed: str | None = None
    industry_feed: str | None = None
    security_master_feed: str | None = None
    macro_feed: str | None = None
    benchmark_feed: str | None = None
    decision_at: datetime | dict[str, datetime] | None = None

    @model_validator(mode="after")
    def valid_request(self):
        """拒绝浮动 latest、空区间以及无时区决策。"""
        if self.start >= self.end_exclusive:
            raise ValueError("PIT 请求日期区间无效")
        if (self.universe is None) == (self.symbols is None):
            raise ValueError("PIT请求须在历史成员版本和显式固定标的范围中选择一个")
        if self.symbols is not None and (
            not self.symbols
            or len(set(self.symbols)) != len(self.symbols)
            or any(not x.strip() for x in self.symbols)
        ):
            raise ValueError("固定研究范围须为非空、无重复的标的身份")
        for name in (
            "price_feed",
            "universe",
            "financial_feed",
            "margin_feed",
            "industry_feed",
            "security_master_feed",
            "macro_feed",
            "benchmark_feed",
        ):
            ref = getattr(self, name)
            if ref is not None and (
                ref.count("@") != 1
                or not all(ref.split("@"))
                or ref.endswith("@latest")
            ):
                raise ValueError("PIT 输入必须是精确 id@revision")
        clocks = (
            self.decision_at.values()
            if isinstance(self.decision_at, dict)
            else [self.decision_at]
            if self.decision_at
            else []
        )
        if any(value.tzinfo is None for value in clocks):
            raise ValueError("PIT 决策时间必须含时区")
        return self


def _research_values(frame):
    """用途资格跟随实际可见值，新值不合格时直接拒绝。"""
    if (
        "_qrs_eligibility" in frame
        and not frame["_qrs_eligibility"].eq("research").all()
    ):
        raise ValueError("请求可见发布的 research 资格不足")
    return frame.drop(
        columns=[name for name in frame if name.startswith("_qrs_")], errors="ignore"
    )


class PITDataPanel:
    """一次加载精确版本，各视图返回副本，日期逐行应用独立可知时间屏障。"""

    @read_operation
    def __init__(self, settings: Settings, request: PITPanelRequest):
        """先冻结成员与日历，再通过公共读取器装载表，绝不触发在线下载。"""
        from qrs.data.assets.index import ReadonlyDataIndex

        self.settings, self.request = settings, request
        self.registry = ReadonlyDataIndex(settings)
        self.universe = None
        if request.universe is not None:
            uid, revision = request.universe.split("@")
            self.universe = load_universe(settings, uid, revision)
            self.symbols = sorted(self.universe.members.symbol.unique())
        else:
            self.symbols = sorted(request.symbols)
        self._selection_symbols = list(self.symbols)
        definition, _ = frozen_feed_contract(
            settings, request.price_feed, require_research=False
        )
        self.contract = definition
        self._contracts = {request.price_feed: definition}
        if definition.frequency not in {"1d", "10m", "4h", "1h"}:
            raise ValueError("PIT面板不支持此原生频率")
        if definition.frequency in {"4h", "1h"} and definition.calendar != "24/7":
            raise ValueError("小时面板要求全天 UTC 合同")
        if definition.data_kind in {"mark_price_bars", "funding_rate"}:
            raise ValueError("标记价与费率不能充当可交易价格")
        self.frequency = definition.frequency
        self.timezone = definition.timezone
        calendar = calendar_for_range(
            definition.calendar,
            request.start,
            pd.Timestamp(request.end_exclusive) - pd.Timedelta(days=1),
        )
        dates = calendar.sessions_in_range(
            request.start,
            (pd.Timestamp(request.end_exclusive) - pd.Timedelta(days=1)).date(),
        )
        self.decisions = {
            day.date().isoformat(): calendar.session_close(day)
            + pd.Timedelta(seconds=1)
            for day in dates
        }
        if definition.calendar == "24/7":
            from qrs.data.quality.continuous_grid import STEPS, continuous_starts

            starts = continuous_starts(
                request.start, request.end_exclusive, self.frequency
            )
            self.decisions = {
                start.date().isoformat()
                if self.frequency == "1d"
                else start + STEPS[self.frequency]: start
                + STEPS[self.frequency]
                + pd.Timedelta(seconds=1)
                for start in starts
            }
        if self.frequency == "10m":
            from qrs.data.quality.bar_grid import intraday_bar_ends

            self.decisions = {
                stamp: stamp for stamp in intraday_bar_ends(calendar, dates)
            }
        if not self.decisions:
            raise ValueError("请求区间没有完整的交易行情网格")
        if isinstance(request.decision_at, dict):
            explicit = {
                pd.Timestamp(day).tz_convert("UTC")
                if self.frequency != "1d"
                else day: pd.Timestamp(at).tz_convert("UTC")
                for day, at in request.decision_at.items()
            }
            if set(explicit) != set(self.decisions):
                raise ValueError("逐日决策时间必须完整覆盖请求交易日")
            self.decisions = explicit
        elif request.decision_at:
            if len(self.decisions) != 1:
                raise ValueError(
                    "单一 decision_at 只适用于单个交易日；多日请传逐日字典"
                )
            self.decisions = {
                day: pd.Timestamp(request.decision_at).tz_convert("UTC")
                for day in self.decisions
            }
        for day, at in self.decisions.items():
            expected_day = (
                day.tz_convert(definition.timezone).date().isoformat()
                if isinstance(day, pd.Timestamp)
                else day
            )
            if definition.calendar == "24/7":
                closed = (
                    pd.Timestamp(day, tz="UTC") + pd.Timedelta(days=1)
                    if self.frequency == "1d"
                    else day
                )
                if at < closed:
                    raise ValueError("全天决策不能早于行情收盘")
            elif at.tz_convert(definition.timezone).date().isoformat() != expected_day:
                raise ValueError("决策时刻必须属于对应交易日期")
        if self.universe is not None:
            members = self.universe.members
            window = members.loc[
                members.effective_from.lt(request.end_exclusive)
                & members.effective_to.fillna("9999-12-31").gt(request.start)
            ]
            if window.groupby("symbol").entity_id.nunique().gt(1).any():
                raise ValueError("研究窗口存在代码复用，须按证券身份拆分行情")
        self._cache = {}
        # 窗口内一直停牌的成员仍须保留，避免同日切片随查询长度变化。
        mask = self.universe_mask
        comparison = self.comparison_mask
        self.symbols = list(comparison.columns[comparison.any(axis=0)])
        if not self.symbols:
            raise ValueError("请求区间没有决策时可知的有效成员")
        self._cache[("universe_mask",)] = mask[self.symbols]
        self._load(request.price_feed)

    def _contract(self, ref):
        """一次验证每个版本，运行内复用不可变语义。"""
        if ref not in self._contracts:
            self._contracts[ref] = frozen_feed_contract(
                self.settings, ref, require_research=False
            )[0]
        return self._contracts[ref]

    def _load(self, ref: str, *, observations=False):
        """复用统一分区读取，辅助事实保留请求起点以前的完整可知历史。"""
        from qrs.data.assets.feed_read import read_feed_frame

        key = (ref, observations)
        from qrs.data.assets.access import check_feed_access

        _, current_manifest = frozen_feed_contract(
            self.settings, ref, require_research=False
        )
        is_margin = ref == self.request.margin_feed
        first = current_manifest["start"] if observations else self.request.start
        end = (
            current_manifest["end_exclusive"]
            if observations
            else self.request.end_exclusive
        )
        if is_margin:
            from .margin import report_calendar

            calendar = report_calendar(self.decisions)
            first = calendar.session_offset(min(self.decisions), -2).date().isoformat()
            end = max(self.decisions)
        check_feed_access(
            self.settings,
            ref.split("@")[0],
            "derive",
            manifest=current_manifest,
            symbols=self._selection_symbols
            if ref == self.request.price_feed or is_margin
            else current_manifest["symbols"],
            start=first,
            end_exclusive=end,
            history=True,
        )
        if key in self._cache:
            return self._cache[key].copy()
        feed_id, revision = ref.split("@")
        row = feed_version(self.registry, feed_id, revision)
        from qrs.data.assets.feed_evidence import feed_manifest

        manifest = feed_manifest(row)
        symbols = manifest["symbols"]
        if ref == self.request.price_feed or is_margin:
            symbols = self.symbols
        frame = read_feed_frame(
            self.registry,
            feed_id,
            revision,
            symbols=symbols,
            fixed_membership=ref == self.request.price_feed
            and self.request.symbols is not None,
            start=first,
            end_exclusive=end,
            allow_missing_symbols=is_margin,
            require_research=True,
            include_history=True,
        )
        if is_margin and frame.empty:
            raise ValueError("两融报告与研究范围没有交集")
        if "available_at" not in frame or frame.available_at.isna().any():
            raise ValueError("PIT 输入缺少可核验的 available_at")
        frame["available_at"] = pd.to_datetime(frame.available_at, utc=True)
        self._cache[key] = frame
        return frame.copy()

    @property
    @read_operation
    def prices(self) -> pd.DataFrame:
        """逐日行情只保留当日决策前已完整发布的记录，不向缺日插值。"""
        return self._daily_prices(self.request.price_feed)

    def _daily_prices(self, ref):
        """行情日期按其合同交易所时区解析，避免 UTC 午夜导致跨日。"""
        frame = self._load(ref)
        definition = self._contract(ref)
        if (
            definition.calendar != self.contract.calendar
            or definition.frequency != self.frequency
        ):
            raise ValueError("行情与基准须使用同一日历和频率；混合日历尚未实现")
        frame["date"] = (
            pd.to_datetime(frame.timestamp, utc=True)
            .dt.tz_convert(definition.timezone)
            .dt.strftime("%Y-%m-%d")
        )
        if self.frequency != "1d":
            if definition.frequency != self.frequency or "bar_end" not in frame:
                raise ValueError("日内面板要求同频完整bar_end，禁止隐式频率转换")
            frame["date"] = pd.to_datetime(frame.bar_end, utc=True)
        if self.request.availability_policy == "session_close":
            if definition.frequency != "1d":
                raise ValueError("收盘可用假设只适用于完整日线")
            calendar = calendar_for_range(
                definition.calendar, frame.date.min(), frame.date.max()
            )
            frame["source_available_at"] = frame.available_at
            frame["available_at"] = pd.to_datetime(
                frame.date.map(
                    lambda day: (
                        pd.Timestamp(day, tz="UTC") + pd.Timedelta(days=1)
                        if definition.calendar == "24/7"
                        else calendar.session_close(day)
                    )
                ),
                utc=True,
            )
            # reported_at表达真实发布时间，获取时间继续留在原列，不能冒充历史发布时间。
            if "reported_at" in frame:
                reported = pd.to_datetime(frame.reported_at, utc=True)
                frame["available_at"] = pd.concat(
                    [frame.available_at, reported], axis=1
                ).max(axis=1)
            if "revision_available_at" in frame:
                frame["available_at"] = pd.concat(
                    [frame.available_at, frame.revision_available_at], axis=1
                ).max(axis=1)
        if definition.price_adjustment == "none":
            for field in ("open", "high", "low", "close"):
                frame["raw_" + field] = frame[field]
            frame["adjclose"] = frame.close
        clocks = frame.date.map(self.decisions)
        selected = frame.loc[
            clocks.notna()
            & frame.available_at.le(clocks)
            & frame.symbol.isin(
                self.symbols
                if ref == self.request.price_feed
                else frame.symbol.unique()
            )
        ]
        selected = selected.sort_values("available_at", kind="stable").drop_duplicates(
            list(definition.key_columns), keep="last"
        )
        return (
            _research_values(selected).set_index(["date", "symbol"]).sort_index().copy()
        )

    @property
    @read_operation
    def margin(self):
        """只接受同市场的完整日度两融报告，热读也复查父版本权限。"""
        from .margin import financing_history

        ref = self.request.margin_feed
        if not ref:
            raise ValueError("请求未声明 margin_feed")
        contract = self._contract(ref)
        if (
            self.frequency != "1d"
            or self.contract.calendar != "XSHG"
            or self.timezone != "Asia/Shanghai"
            or contract.calendar != self.contract.calendar
            or contract.timezone != self.timezone
            or contract.frequency != "1d"
            or contract.topic != "cn_margin"
            or contract.time_basis != "report_date"
            or (contract.field_units or {}).get("financing_balance") != "CNY"
        ):
            raise ValueError("两融明细要求中国日频、报告日期及人民币金额合同")
        frame = self._load(ref, observations=True)
        return financing_history(frame, self.decisions, self.symbols)

    def _sec_issuers(self, ref: str, decision):
        """沿精确父版本链读取已审计的 SEC 发行人关系，禁止当前映射回填历史。"""
        from qrs.data.assets.paths import resolve_dataset
        from qrs.data.pipelines.ingestion import _validated_snapshot

        feed_id, revision = ref.split("@")
        mappings = []
        seen = set()
        while revision is not None:
            if revision in seen:
                raise ValueError("SEC 父版本关系存在环")
            seen.add(revision)
            row = feed_version(self.registry, feed_id, revision)
            manifest = read_json(Path(row["path"]) / "manifest.json")
            originals = []
            for source in manifest.get("source_refs", []):
                if source.get("source_id") == "sec":
                    originals.append(
                        resolve_dataset(
                            self.settings,
                            source["source_id"],
                            source["dataset_id"],
                            source["revision"],
                        )
                    )
            for original in originals:
                source_manifest, _ = _validated_snapshot(original)
                for issuer in source_manifest["request"]["query"].get("issuers", []):
                    symbol = issuer["instrument_id"].split(":", 1)[1]
                    day = decision.tz_convert("America/New_York").date().isoformat()
                    if (
                        symbol in self.symbols
                        and issuer["valid_from"] <= day < issuer["valid_to"]
                    ):
                        if issuer["mapping_status"] != "historically_verified":
                            raise ValueError(
                                "PIT 读取要求历史已核验的发行人关系，当前样本映射不足"
                            )
                        mappings.append({"symbol": symbol, "cik": issuer["cik"]})
            revision = manifest.get("parent_revision")
        if not mappings:
            raise ValueError("PIT SEC 输入缺少历史发行人映射")
        result = pd.DataFrame(mappings).drop_duplicates()
        if result.symbol.duplicated().any():
            raise ValueError("PIT SEC 发行人关系冲突")
        return result

    @read_operation
    def fundamentals(self, concepts=None) -> pd.DataFrame:
        """复用 SEC 的期间修订选择，按最新已披露期间形成逐日宽表。"""
        from .sec_read import select_as_of

        ref = self.request.financial_feed
        if ref is None:
            raise ValueError("请求未声明 financial_feed")
        feed_id, revision = ref.split("@")
        row = feed_version(self.registry, feed_id, revision)
        frame = self._load(ref, observations=True)
        metric = "metric" if "metric" in frame else "concept"
        concepts = (
            list(concepts) if concepts is not None else sorted(frame[metric].unique())
        )
        if not concepts or set(concepts) - set(frame[metric]):
            raise ValueError("财务概念为空或超出冻结输入")
        cache_key = ("fundamentals", tuple(concepts))
        if cache_key in self._cache:
            return self._cache[cache_key].copy()
        if self._contract(ref).provider != "sec":
            return self._standard_fundamentals(frame, concepts, row)
        event_times = frame.available_at.copy()
        if "reported_at" in frame:
            reported = pd.to_datetime(frame.reported_at, utc=True)
            event_times = event_times.where(event_times.ge(reported), reported)
        event_times = np.sort(
            event_times.dropna().astype("datetime64[ns, UTC]").astype("int64").unique()
        )
        previous_event, previous_wide = None, None
        output = []
        for day, decision in self.decisions.items():
            event = np.searchsorted(event_times, decision.value, side="right")
            if self._contract(ref).provider != "sec" and event == previous_event:
                if previous_wide is not None:
                    wide = previous_wide.copy()
                    wide["date"] = day
                    output.append(wide.reset_index())
                continue
            metadata = {
                "request": {
                    "query": {
                        "start": min(row["start"], self.request.start),
                        "end_exclusive": max(
                            self.request.end_exclusive, row["end_exclusive"]
                        ),
                    }
                }
            }
            known = select_as_of(frame, metadata, decision, metrics=concepts)
            if "reported_at" in known:
                known = known.loc[
                    pd.to_datetime(known.reported_at, utc=True).le(decision)
                ]
            if self._contract(ref).provider == "sec":
                known = known.drop(columns=["symbol"], errors="ignore").merge(
                    self._sec_issuers(ref, decision), on="cik", validate="many_to_many"
                )
            known = known.loc[known.symbol.isin(self.symbols)].sort_values(
                ["symbol", metric, "period_end", "available_at"]
            )
            if known.empty:
                previous_event, previous_wide = event, None
                continue
            known = _research_values(
                known.drop_duplicates(["symbol", metric], keep="last")
            )
            wide = known.pivot(index="symbol", columns=metric, values="value").reindex(
                columns=concepts
            )
            previous_event, previous_wide = event, wide.copy()
            wide["date"] = day
            output.append(wide.reset_index())
        if not output:
            return pd.DataFrame(columns=["date", "symbol", *concepts]).set_index(
                ["date", "symbol"]
            )
        result = (
            pd.concat(output, ignore_index=True)
            .set_index(["date", "symbol"])
            .sort_index()
        )
        self._cache[cache_key] = result
        return result.copy()

    def _standard_fundamentals(self, frame, concepts, row):
        """按每份申报的有效区间批量对齐，复用SEC期间与修订选择的排序合同。"""
        from .sec_read import KEYS, select_as_of

        metadata = {
            "request": {
                "query": {
                    "start": min(row["start"], self.request.start),
                    "end_exclusive": max(
                        row["end_exclusive"], self.request.end_exclusive
                    ),
                }
            }
        }
        select_as_of(frame, metadata, max(self.decisions.values()), metrics=concepts)
        ordered = frame.loc[
            frame.symbol.isin(self.symbols) & frame.metric.isin(concepts)
        ].sort_values([*KEYS, "available_at", "accession_number"], na_position="first")
        next_at = ordered.groupby(KEYS, dropna=False).available_at.shift(-1)
        ordered = ordered.assign(_next_at=next_at).sort_values(
            ["symbol", "metric", "period_end", "available_at"]
        )
        clocks = pd.DatetimeIndex(self.decisions.values()).as_unit("ns").asi8
        dates = np.array(list(self.decisions), dtype=object)
        outputs = []
        for (symbol, metric), group in ordered.groupby(
            ["symbol", "metric"], sort=False
        ):
            start = pd.DatetimeIndex(group.available_at).as_unit("ns").asi8
            stop = pd.DatetimeIndex(group._next_at).as_unit("ns").asi8.copy()
            stop[stop == np.iinfo(np.int64).min] = np.iinfo(np.int64).max
            visible = (start[:, None] <= clocks) & (clocks < stop[:, None])
            if "reported_at" in group:
                published = pd.to_datetime(group.reported_at, utc=True)
                visible &= published.notna().to_numpy()[:, None] & (
                    pd.DatetimeIndex(published).as_unit("ns").asi8[:, None] <= clocks
                )
            positions = np.where(visible, np.arange(len(group))[:, None], -1).max(
                axis=0
            )
            known = positions >= 0
            if known.any():
                _research_values(group.iloc[positions[known]])
                outputs.append(
                    pd.DataFrame(
                        {
                            "date": dates[known],
                            "symbol": symbol,
                            "metric": metric,
                            "value": group.value.to_numpy()[positions[known]],
                        }
                    )
                )
        result = (
            pd.concat(outputs, ignore_index=True)
            .pivot(index=["date", "symbol"], columns="metric", values="value")
            .reindex(columns=concepts)
            .sort_index()
            if outputs
            else pd.DataFrame(columns=["date", "symbol", *concepts]).set_index(
                ["date", "symbol"]
            )
        )
        result.columns.name = None
        self._cache[("fundamentals", tuple(concepts))] = result
        return result.copy()

    @property
    @read_operation
    def industry(self) -> pd.DataFrame:
        """沿用 SEC 行业时点读取；标准化事件表使用同模块的公共选择器。"""
        from qrs.data.sources.us.sec.sec_industry import (
            select_known_industry,
        )

        ref = self.request.industry_feed
        if ref is None:
            raise ValueError("请求未声明 industry_feed")
        frame = self._load(ref, observations=True)
        if self._contract(ref).provider != "sec":
            return self._standard_industry(frame)
        output = []
        for day, decision in self.decisions.items():
            local_frame = frame
            if self._contract(ref).provider == "sec":
                mappings = self._sec_issuers(ref, decision)
                local_frame = frame.drop(columns=["symbol"], errors="ignore").merge(
                    mappings, on="cik", validate="many_to_many"
                )
            known = select_known_industry(local_frame, decision, self.symbols)
            if known.empty:
                continue
            known = _research_values(known)
            known["date"] = day
            output.append(known)
        if not output:
            return pd.DataFrame(columns=["date", "symbol", "sic"]).set_index(
                ["date", "symbol"]
            )
        return (
            pd.concat(output, ignore_index=True)
            .set_index(["date", "symbol"])
            .sort_index()
        )

    def _standard_industry(self, frame):
        """按每个行业发布事件做一次二分对齐，逐时点保留真实层级。"""
        key = ("industry",)
        if key in self._cache:
            return self._cache[key].copy()
        frame = frame.loc[frame.available_at.le(max(self.decisions.values()))]
        outputs = []
        dates = list(self.decisions)
        clocks = pd.DatetimeIndex(self.decisions.values()).as_unit("ns").asi8
        for _symbol, group in frame.loc[frame.symbol.isin(self.symbols)].groupby(
            "symbol"
        ):
            levels = [
                name
                for name in ("sic", "sector", "industry", "subindustry")
                if name in group
            ]
            conflicts = (
                group.groupby("available_at")[levels]
                .nunique(dropna=False)
                .gt(1)
                .any(axis=1)
            )
            if conflicts.any():
                raise ValueError("行业同时刻标签冲突")
            group = (
                group.sort_values("available_at")
                .drop_duplicates("available_at", keep="last")
                .reset_index(drop=True)
            )
            positions = (
                np.searchsorted(
                    pd.DatetimeIndex(group.available_at).as_unit("ns").asi8,
                    clocks,
                    side="right",
                )
                - 1
            )
            valid = positions >= 0
            chosen = _research_values(group.iloc[positions[valid]].copy())
            if (
                "status" in chosen
                and not chosen.status.isin(["valid", "missing_sic"]).all()
            ):
                raise ValueError("行业事实状态冲突")
            chosen["date"] = np.array(dates, dtype=object)[valid]
            outputs.append(chosen)
        result = (
            pd.concat(outputs, ignore_index=True)
            .set_index(["date", "symbol"])
            .sort_index()
            if outputs
            else pd.DataFrame(columns=["date", "symbol", "sic"]).set_index(
                ["date", "symbol"]
            )
        )
        self._cache[key] = result
        return result.copy()

    def _asof_observations(self, ref):
        """证券主档和宏观版本同样逐日按 available_at 向后选择。"""
        if ref is None:
            raise ValueError("请求未声明该辅助输入")
        frame = self._load(ref, observations=True)
        output = []
        for day, decision in self.decisions.items():
            known = (
                frame.loc[frame.available_at.le(decision)]
                .sort_values(["symbol", "timestamp", "available_at"])
                .drop_duplicates("symbol", keep="last")
                .copy()
            )
            known = _research_values(known)
            known["date"] = day
            output.append(known)
        return (
            pd.concat(output, ignore_index=True)
            .set_index(["date", "symbol"])
            .sort_index()
        )

    @property
    @read_operation
    def security_master(self):
        """决策时可知的证券主档。"""
        return self._asof_observations(self.request.security_master_feed)

    @property
    @read_operation
    def macro(self):
        """决策时可知的宏观历史版本，未来修订不回填。"""
        return self._asof_observations(self.request.macro_feed)

    @property
    @read_operation
    def benchmark(self):
        """具有同一决策屏障的冻结基准。"""
        if not self.request.benchmark_feed:
            raise ValueError("请求未声明 benchmark_feed")
        return self._daily_prices(self.request.benchmark_feed)

    @property
    @read_operation
    def universe_mask(self):
        """成员生效区间与真实决策可知时刻共同约束可交易掩码。"""
        key = ("universe_mask",)
        if key not in self._cache:
            self._cache[key] = (
                pd.DataFrame(
                    True,
                    index=pd.Index(self.decisions, name="date"),
                    columns=self.symbols,
                )
                if self.universe is None
                else membership_mask(
                    self.universe,
                    list(self.decisions),
                    self.symbols,
                    decision_at=self.decisions,
                    bar_timestamps=self.frequency != "1d",
                    timezone=self.timezone,
                )
            )
        return self._cache[key].copy()

    @property
    @read_operation
    def comparison_mask(self):
        """重建当时可知的比较全集，保留停牌成员和未入选证券。"""
        if self.universe is None:
            return self.universe_mask
        return membership_mask(
            self.universe,
            list(self.decisions),
            self._selection_symbols,
            decision_at=self.decisions,
            bar_timestamps=self.frequency != "1d",
            timezone=self.timezone,
            include_suspended=True,
        )

    @property
    @read_operation
    def delisting_returns(self):
        """退市日补偿事件，未知收益保持空值。"""
        if self.universe is None:
            return pd.DataFrame(columns=["symbol", "delisted_at", "delisting_return"])
        return delisting_events(
            self.universe, self.request.start, self.request.end_exclusive
        )

    def lineage(self) -> dict:
        """完整精确父身份可直接写入实验冻结清单。"""
        return {
            name: getattr(self.request, name)
            for name in (
                "price_feed",
                "universe",
                "financial_feed",
                "margin_feed",
                "industry_feed",
                "security_master_feed",
                "macro_feed",
                "benchmark_feed",
            )
            if getattr(self.request, name) is not None
        }

    def research_assumptions(self) -> dict:
        """报告可知时间与供应商修订证据边界，不把日期快照声明为旧修订原件。"""
        result = {
            "fixed_symbols": self.request.symbols,
            "universe_availability_mode": self.universe.manifest.get(
                "availability_mode", "effective_date_assumed"
            )
            if self.universe is not None
            else "explicit_fixed_research_scope",
            "universe_revision_provenance": self.universe.manifest.get(
                "revision_provenance", {}
            )
            if self.universe is not None
            else {},
            "price_availability": self.request.availability_policy,
            "combined_available_at": (
                "decision_at; conservative upper bound, not source publication time"
            ),
        }
        if (
            self.request.security_master_feed
            and self.request.security_master_feed.startswith("massive.")
        ):
            result["security_master_vendor_revision_limit"] = MASSIVE_REVISION_LIMIT
        return result
