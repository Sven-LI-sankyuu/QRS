"""声明数据来源、获取请求和冻结版本引用。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from qrs.contracts import StrictModel


class DataSourceDefinition(StrictModel):
    """描述一个行情数据源适配器及其稳定能力。"""

    source_id: str = Field(min_length=1, pattern=r"^\S+$")
    name: str = Field(min_length=1, pattern=r"\S")
    description: str = Field(min_length=1, pattern=r"\S")
    markets: list[str]
    frequencies: list[str]
    supports_incremental_update: bool
    update_description: str | None = None
    data_kinds: list[str] = Field(default_factory=lambda: ["equity_bars"], min_length=1)
    supports_ingestion: bool = False
    research_ready: bool = True

    @field_validator("markets", "frequencies", "data_kinds")
    @classmethod
    def validate_labels(cls, values: list[str]) -> list[str]:
        """数据源能力标签逐项必填，空白值不能作为有效能力登记。"""
        if any(not value or any(char.isspace() for char in value) for value in values):
            raise ValueError("数据源能力标签不能为空或包含空白字符")
        return values

    @model_validator(mode="after")
    def validate_update_description(self) -> DataSourceDefinition:
        """股票行情必须声明市场和频率，增量能力必须提供使用条件。"""
        if "equity_bars" in self.data_kinds and (
            not self.markets or not self.frequencies
        ):
            raise ValueError("股票行情数据源必须填写 markets 和 frequencies")
        if self.supports_incremental_update and (
            not self.update_description or not self.update_description.strip()
        ):
            raise ValueError("支持增量更新的数据源必须填写 update_description")
        return self


class DatasetDownloadRequest(StrictModel):
    """定义常见市场行情下载器共享的创建请求。"""

    dataset_id: str
    symbols_path: str
    start: date
    end_exclusive: date
    frequency: Literal["1d"] = "1d"
    request_interval: float = Field(default=0.8, ge=0)
    max_attempts: int = Field(default=6, ge=1)
    timeout: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def validate_period(self) -> DatasetDownloadRequest:
        """保证下载区间是有效半开区间。"""
        if self.end_exclusive <= self.start:
            raise ValueError("end_exclusive 必须晚于 start")
        return self


class DatasetUpdateRequest(StrictModel):
    """定义从既有 revision 追加新区间的数据更新请求。"""

    dataset_id: str
    base_revision: str
    end_exclusive: date
    overlap_days: int = Field(default=45, ge=7, le=365)
    request_interval: float = Field(default=0.8, ge=0)
    max_attempts: int = Field(default=6, ge=1)
    timeout: float = Field(default=30.0, gt=0)


class DatasetSubsetRequest(StrictModel):
    """定义从已发布 revision 派生严格标的子集的请求。"""

    dataset_id: str
    base_dataset_id: str
    base_revision: str
    symbols_path: str | None = None
    exclude_symbols: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_selection(self) -> DatasetSubsetRequest:
        """要求显式包含清单或显式排除清单二选一。"""
        if (self.symbols_path is None) == (not self.exclude_symbols):
            raise ValueError("symbols_path 与 exclude_symbols 必须且只能提供一种")
        return self


class BenchmarkRef(StrictModel):
    """精确引用一份独立基准行情 revision。"""

    source_id: str
    dataset_id: str
    revision: str
    symbol: str
    instrument_mapping_revision: str | None = "us-equity-smart-v1"


class DatasetRef(StrictModel):
    """精确引用一份已经审计的数据快照。"""

    source_id: str = Field(min_length=1, pattern=r"^\S+$")
    dataset_id: str = Field(min_length=1, pattern=r"^\S+$")
    feed_id: str | None = None
    revision: str = Field(min_length=1, pattern=r"^\S+$")
    symbols: list[str]
    start: date
    end_exclusive: date
    frequency: Literal["1m", "5m", "10m", "15m", "1h", "4h", "1d"] = "1d"
    instrument_mapping_revision: str | None = "us-equity-smart-v1"
    price_adjustment: Literal["total_return", "none", "raw", "split"] = "total_return"
    availability_policy: Literal["reported_at", "session_close"] = "reported_at"
    benchmark: BenchmarkRef | None = None
    universe_revision: str | None = None
    survivorship_bias: Literal[
        "point_in_time", "current_constituents", "fixed_scope"
    ] = "current_constituents"

    @model_validator(mode="before")
    @classmethod
    def resolve_feed_identity(cls, value):
        """允许直接冻结 feed_id，拒绝把标准源和其他来源身份同时指定。"""
        if isinstance(value, dict) and value.get("feed_id"):
            identity = value["feed_id"]
            if (
                value.get("source_id", "data_feed") != "data_feed"
                or value.get("dataset_id", identity) != identity
            ):
                raise ValueError("feed_id 与 source_id、dataset_id 的冻结身份冲突")
            return {**value, "source_id": "data_feed", "dataset_id": identity}
        return value

    @model_validator(mode="after")
    def validate_period(self) -> DatasetRef:
        """保证回测区间有效且股票清单非空。"""
        if self.end_exclusive <= self.start:
            raise ValueError("end_exclusive 必须晚于 start")
        if not self.symbols:
            raise ValueError("symbols 不能为空")
        if any(
            not symbol or any(char.isspace() for char in symbol)
            for symbol in self.symbols
        ):
            raise ValueError("symbols 中的每个代码都必须填写且不含空白字符")
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("symbols 不能重复")
        return self


class CrossFrequencyDatasetRef(StrictModel):
    """精确引用一份内含动态证券范围的跨频 Dataset。"""

    source_id: str = Field(min_length=1, pattern=r"^\S+$")
    dataset_id: str = Field(min_length=1, pattern=r"^\S+$")
    revision: str = Field(min_length=1, pattern=r"^\S+$")
    data_contract: str = Field(min_length=1, pattern=r"^\S+$")
    start: date
    end_exclusive: date
    frequency: Literal["mixed"] = "mixed"
    quality_requirement: Literal["research_ready", "exploration_ready"] = (
        "research_ready"
    )
    survivorship_bias: Literal[
        "point_in_time", "current_constituents", "fixed_scope"
    ] = "point_in_time"
    symbols: list[str] = Field(
        default_factory=list,
        max_length=0,
        description="跨频 Dataset 的动态证券范围由不可变成员表定义，静态列表必须为空。",
    )

    @model_validator(mode="after")
    def validate_period(self) -> CrossFrequencyDatasetRef:
        """保证跨频数据区间有效。"""
        if self.end_exclusive <= self.start:
            raise ValueError("end_exclusive 必须晚于 start")
        return self


class ExternalDatasetRef(StrictModel):
    """引用标准外部回测中冻结的品种集合、时间尺度与核心证据摘要。"""

    source_id: Literal["external"] = "external"
    engine_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    dataset_id: str = Field(min_length=1)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    symbols: list[str] = Field(min_length=1)
    start: date
    end_exclusive: date
    frequency: str = Field(min_length=1, pattern=r"^\S+$")

    @model_validator(mode="after")
    def validate_evidence(self) -> ExternalDatasetRef:
        """核验标准包的实际标的与覆盖区间。"""
        if (
            self.end_exclusive <= self.start
            or any(not symbol.strip() for symbol in self.symbols)
            or len(set(self.symbols)) != len(self.symbols)
        ):
            raise ValueError("通用外部品种引用需要明确的标的和有效区间")
        return self


class PlannedExternalDatasetRef(StrictModel):
    """引用已冻结的外部测试条件，允许保留尚无任何已执行结果的实验。"""

    source_id: Literal["external_plan"] = "external_plan"
    engine_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
    dataset_id: str = Field(min_length=1, pattern=r"\S")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    parameters_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    symbols: list[str] = Field(min_length=1)
    start: date
    end_exclusive: date
    frequency: str = Field(pattern=r"^\S+$")

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        """冻结合法品种、标签与日历范围，保留 MT5 引擎本名。"""
        if (
            (
                self.engine_id.casefold() == "mt5"
                and (self.engine_id != "mt5" or len(self.symbols) != 1)
            )
            or self.end_exclusive <= self.start
            or any(not symbol.strip() for symbol in self.symbols)
            or len(set(self.symbols)) != len(self.symbols)
        ):
            raise ValueError("外部计划的引擎、品种或日期区间无效")
        return self


type ExecutableDatasetRef = DatasetRef | CrossFrequencyDatasetRef


type ExperimentDatasetRef = (
    ExecutableDatasetRef | ExternalDatasetRef | PlannedExternalDatasetRef
)


class FredStatePolicy(StrictModel):
    """冻结宏观状态的观察选择和同日期限差的最大陈旧时间。"""

    definition_version: Literal["us-macro-state-v1"] = "us-macro-state-v1"
    level_selection: Literal["latest_known_observation"] = "latest_known_observation"
    term_spread_pairing: Literal["latest_common_observed_date"] = (
        "latest_common_observed_date"
    )
    term_spread_max_age_days: int = Field(default=4, ge=0, le=365)


class FredResearchRef(StrictModel):
    """冻结辅助宏观数据、日期精度政策和明确的历史决策时刻。"""

    source_id: Literal["fred"] = "fred"
    dataset_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    revision: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    series_ids: list[str] = Field(min_length=1)
    decision_times: list[datetime] = Field(min_length=1)
    availability_policy: Literal["next_day_america_chicago"] = (
        "next_day_america_chicago"
    )
    definition_version: Literal["us-macro-native-v1"] = "us-macro-native-v1"
    state_policy: FredStatePolicy | None = None

    @model_validator(mode="after")
    def check_selection(self) -> FredResearchRef:
        """拒绝重复主体、重复时刻和未明确时区的历史时刻。"""
        if len(set(self.series_ids)) != len(self.series_ids):
            raise ValueError("FRED 辅助引用含重复序列")
        if any(instant.tzinfo is None for instant in self.decision_times):
            raise ValueError("FRED 决策时刻必须包含时区")
        if len(set(self.decision_times)) != len(self.decision_times):
            raise ValueError("FRED 辅助引用含重复决策时刻")
        if self.state_policy is not None and not {"DGS2", "DGS10"}.issubset(
            self.series_ids
        ):
            raise ValueError("期限差状态要求同时引用 DGS2 和 DGS10")
        return self
