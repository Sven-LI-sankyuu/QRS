"""冻结多因子排名配方、参数和双端模板入口，研究与交易使用相同声明。"""

from datetime import date
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.data.instruments.binance import BinanceInstrument


class MultiFactorRankParameters(BaseModel):
    """校验三个 Factor 的窗口、选择比例和调仓频率。"""

    model_config = ConfigDict(extra="forbid")
    include_trend: bool = Field(default=True, description="显式选择两项或三项因子配方")
    exit_date: str | None = Field(
        default=None, description="事先声明的退出信号日，需留出下一成交日"
    )
    score_factor_id: str | None = Field(
        default=None, description="使用与本模板输入一致的登记线性分数。"
    )
    first_offset: int = Field(
        default=0, ge=0, description="完整输入后额外等待的交易日数。"
    )
    factor_values_refs: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="组件原值或最终合成值的精确版本，省略时同源计算。",
    )
    capital: float = Field(
        gt=0,
        description=("账户初始资金，使用数据集声明的计价货币，由冻结的组合配置提供。"),
    )
    gross_exposure: float = Field(
        gt=0,
        le=1,
        description=(
            "目标总敞口与资金基数的比例，由冻结的组合配置提供；资金基数按"
            " portfolio.sizing_basis 选择初始资金"
            "或当前权益，实际持仓还受策略规则与整股成交约束。"
        ),
    )
    momentum_window: int = Field(
        default=60, ge=2, le=252, description="计算动量因子所用的交易日回看窗口。"
    )
    trend_window: int = Field(
        default=100,
        ge=2,
        le=504,
        description="计算价格相对移动平均趋势信号的交易日窗口。",
    )
    volatility_window: int = Field(
        default=20,
        ge=3,
        le=252,
        description="使用历史日收益估算年化波动率的交易日窗口。",
    )
    top_fraction: float = Field(
        default=0.3,
        gt=0,
        le=1,
        description=(
            "按信号从高到低选择的资产比例；实际选入数量按策略的取整规则确定。"
        ),
    )
    top_n: int | None = Field(
        default=None, ge=1, description="固定选入数量，指定后取代默认分位"
    )
    allocation: Literal["equal", "inverse_volatility"] = Field(
        default="equal", description="入选后等权或按完整波动率窗口的样本波动率倒数定权"
    )
    rank_buffer: int = Field(default=0, ge=0, description="旧仓保留的额外名次")
    weight_buffer: float = Field(
        default=0, ge=0, lt=1, description="旧仓免调权重偏差，退出与风险上限优先"
    )
    normalization: Literal["rank", "zscore"] = Field(
        default="rank", description="方向调整后的平均百分秩或截面标准分"
    )
    weighting: Literal["equal", "rolling_ic", "rolling_information_ratio"] = Field(
        default="equal", description="因子等权、滚动排序相关或排序相关均值与标准差之比"
    )
    ic_lookback: int = Field(default=60, ge=2, description="滚动权重最多使用的成熟期数")
    ic_min_periods: int = Field(
        default=20, ge=2, description="滚动权重开始计算所需的成熟期数"
    )
    rebalance_interval: int = Field(
        default=20, ge=1, le=126, description="两次计划调仓之间的交易日数。"
    )
    price_add: float = Field(
        default=0.0,
        ge=0,
        description=(
            "下单限价相对当前价格的偏移，单位为报价货币；买单加偏移、卖单"
            "减偏移，成交价格仍由执行引擎确定。"
        ),
    )

    @model_validator(mode="after")
    def validate_recipe(self) -> Self:
        """引用只能覆盖已选实例，退出日期必须可以被明确解析。"""
        from qrs.experiment.artifacts.factor_values import FactorValuesRef

        allowed = {"momentum", "low_volatility"} | (
            {"trend"} if self.include_trend else set()
        )
        score = self.score_factor_id or "multi_factor_score"
        if self.score_factor_id and self.weighting != "equal":
            raise ValueError("固定登记配方不能再滚动定权")
        if score in allowed or set(self.factor_values_refs) - (allowed | {score}):
            raise ValueError("引用包含配方外实例或重名")
        for key, value in self.factor_values_refs.items():
            ref = FactorValuesRef.model_validate(value)
            if ref.stage != ("combined" if key == score else "raw"):
                raise ValueError(f"{key} 引用阶段不符")
        if self.ic_min_periods > self.ic_lookback:
            raise ValueError("滚动最少期数超过窗口")
        if self.top_n is not None and self.top_fraction != 0.3:
            raise ValueError("固定名额与自定义分位只能选择一项")
        if self.exit_date:
            date.fromisoformat(self.exit_date)
        return self


class MultiFactorRankStrategy:
    """声明多因子配方，由同一原生模板执行历史与持续模拟。"""

    requires_canonical_bundle = True

    @staticmethod
    def vnpy_template() -> type[Any]:
        """只在交易执行时加载 VN.py。"""
        from qrs.strategy.adapters.vnpy.factor_rank import FactorRankTemplate

        return FactorRankTemplate

    @classmethod
    def factor_research_parameters(
        cls, parameters: dict[str, Any], asset_count: int
    ) -> dict[str, Any]:
        """声明三个实际组件、方向、排名与等权综合分数。"""
        result: dict[str, Any] = {
            "factors": [
                {
                    "factor_key": "momentum",
                    "factor_id": "price_momentum",
                    "parameters": {
                        "lookback": int(parameters["momentum_window"]),
                        "skip_recent": 0,
                    },
                    "processing": {"normalization": "rank"},
                },
                {
                    "factor_key": "trend",
                    "factor_id": "moving_average_distance",
                    "parameters": {"window": int(parameters["trend_window"])},
                    "processing": {"normalization": "rank"},
                },
                {
                    "factor_key": "low_volatility",
                    "factor_id": "rolling_volatility",
                    "parameters": {
                        "window": int(parameters["volatility_window"]),
                        "annualization_days": 252,
                    },
                    "processing": {
                        "direction_multiplier": -1,
                        "normalization": "rank",
                    },
                },
            ],
            "evaluation": {
                "schema_version": "3.0",
                "labels": [{"label_key": "next_close", "horizon": 1}],
                "analyses": [
                    {
                        "kind": "cross_sectional",
                        "output_keys": ["momentum", "low_volatility"],
                        "label_keys": ["next_close"],
                        "min_assets": min(3, asset_count),
                        "quantiles": min(3, asset_count),
                    }
                ],
            },
            "combinations": [
                {
                    "output_key": "multi_factor_score",
                    "weights": {
                        "momentum": 1 / 3,
                        "trend": 1 / 3,
                        "low_volatility": 1 / 3,
                    },
                }
            ],
            "outputs": {"relations": False, "combinations": True},
        }

        if not parameters.get("include_trend", True):
            result["factors"] = [
                x for x in result["factors"] if x["factor_key"] != "trend"
            ]
            result["combinations"][0]["weights"] = {
                "momentum": 0.5,
                "low_volatility": 0.5,
            }
        if parameters.get("weighting", "equal") != "equal":
            result["combinations"] = [
                dict(
                    output_key="multi_factor_score",
                    method=parameters["weighting"],
                    factor_keys=[f["factor_key"] for f in result["factors"]],
                    horizon=1,
                    lookback=parameters.get("ic_lookback", 60),
                    min_periods=parameters.get("ic_min_periods", 20),
                )
            ]
        for item in result["factors"]:
            item["processing"]["normalization"] = parameters.get(
                "normalization", "rank"
            )
            reference = parameters.get("factor_values_refs", {}).get(item["factor_key"])
            if reference is not None:
                item["values_ref"] = reference
        score = parameters.get("score_factor_id") or "multi_factor_score"
        result["evaluation"]["analyses"][0]["output_keys"] = [
            x["factor_key"] for x in result["factors"]
        ]
        result["evaluation"]["analyses"].append(
            dict(
                result["evaluation"]["analyses"][0],
                output_keys=[score],
                stages=["combined"],
            )
        )
        ref = parameters.get("factor_values_refs", {}).get(score)
        if parameters.get("score_factor_id"):
            from qrs.experiment.research.factor_parameters import FactorInstanceConfig
            from qrs.factor.definition.linear import expand_linear
            from qrs.factor.definition.registry import get_factor

            definition = get_factor(score).definition
            if "linear_recipe" not in definition.source_metadata:
                raise ValueError(f"{score} 不是登记线性分数")
            leaves, nodes = expand_linear(definition, score)
            actual = {
                x["factor_key"]: FactorInstanceConfig.model_validate(x).model_copy(
                    update={"values_ref": None}
                )
                for x in result["factors"]
            }
            if leaves != actual:
                raise ValueError(f"{score} 的窗口、方向或处理与排名策略不一致")
            result["combinations"] = [
                node.model_dump(mode="json") for node in nodes.values()
            ]
        if ref:
            result["combinations"][-1]["values_ref"] = ref
        return result


class SpotRankParameters(MultiFactorRankParameters):
    """按确认周期计窗口，价格变动使用同一币对的原生收盘价。"""

    frequency: Literal["1h", "4h", "1d"] = Field(
        description="决策周期，4h 使用 1h 聚合"
    )
    instruments: list[BinanceInstrument] = Field(
        min_length=2, description="各交易对在回放期生效的真实现货规格与版本"
    )

    @model_validator(mode="after")
    def spot_only(self):
        """本模板仅从确认的现货价格流计算，不接受股票日线原值。"""
        if (
            self.factor_values_refs
            or self.score_factor_id
            or any(i.product != "spot" for i in self.instruments)
        ):
            raise ValueError("现货排名仅允许同源计算与现货规格")
        if len({i.identity for i in self.instruments}) != len(self.instruments):
            raise ValueError("重复的现货规格")
        return self


class SpotRankStrategy:
    """复用排名和账户反馈规则，原生策略模板负责交易单位映射。"""

    @staticmethod
    def vnpy_template():
        """延迟加载可选引擎。"""
        from qrs.strategy.adapters.vnpy.factor_rank import SpotRankTemplate

        return SpotRankTemplate

    @staticmethod
    def run_sparse_backtest(settings, config):
        """通过原生组合引擎回放完整 UTC 时间切片。"""
        from qrs.experiment.backtest.engines.vnpy.continuous import spot_backtest

        return spot_backtest(settings, config)
