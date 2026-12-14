"""按稳定策略身份登记工厂，仅在选用策略时导入其实现和参数模型。

请求策略目录时加载目录定义；定义按本机登记文件身份缓存，核心查询构造保持惰性。
所有正式创建仍校验完整参数与描述，工厂结果在进程内复用。
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from qrs.config import get_settings
from qrs.contracts import RunMode, validate_parameter_descriptions
from qrs.io import FileIdentity, file_identity, read_json, sha256_file
from qrs.optional_dependencies import optional_import_error
from qrs.strategy.definition.contracts import (
    StrategyBusinessFamily,
    StrategyCompatibility,
    StrategyDefinition,
    StrategyFunctionalKind,
)

from .mt5 import mt5_registrations


@cache
def _register_equal_weight_buy_hold() -> tuple[
    StrategyDefinition, type, type[BaseModel]
]:
    """加载 equal_weight_buy_hold 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.equal_weight import (
        DESCRIPTION as EQUAL_WEIGHT_DESCRIPTION,
    )
    from qrs.experiment.backtest.engines.vnpy.strategies.equal_weight import (
        EqualWeightBuyHoldStrategy,
        EqualWeightParameters,
    )

    return (
        StrategyDefinition(
            strategy_id="equal_weight_buy_hold",
            name="美股日线等权买入持有",
            description=EQUAL_WEIGHT_DESCRIPTION,
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.BENCHMARK,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=[
                "open",
                "high",
                "low",
                "close",
                "volume",
            ],
            default_parameters={"price_add": 0.0},
        ),
        EqualWeightBuyHoldStrategy,
        EqualWeightParameters,
    )


@cache
def _register_cross_sectional_momentum() -> tuple[
    StrategyDefinition, type, type[BaseModel]
]:
    """加载 cross_sectional_momentum 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.momentum import (
        CrossSectionalMomentumStrategy,
        MomentumParameters,
    )

    return (
        StrategyDefinition(
            strategy_id="cross_sectional_momentum",
            name="美股日线横截面动量",
            description="按回看期收益率选择强势标的，并按固定间隔等额调仓。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "lookback": 20,
                "top_fraction": 0.3,
                "rebalance_interval": 5,
                "price_add": 0.0,
            },
        ),
        CrossSectionalMomentumStrategy,
        MomentumParameters,
    )


@cache
def _register_moving_average_trend() -> tuple[
    StrategyDefinition, type, type[BaseModel]
]:
    """加载 moving_average_trend 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.moving_average import (
        MovingAverageParameters,
        MovingAverageTrendStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="moving_average_trend",
            name="美股日线移动平均趋势",
            description="逐标的比较当前价格与此前移动均线，等额持有上升趋势标的。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "window": 20,
                "rebalance_interval": 5,
                "price_add": 0.0,
            },
        ),
        MovingAverageTrendStrategy,
        MovingAverageParameters,
    )


@cache
def _register_dual_moving_average() -> tuple[StrategyDefinition, type, type[BaseModel]]:
    """加载 dual_moving_average 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.dual_moving_average import (
        DualMovingAverageParameters,
        DualMovingAverageStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="dual_moving_average",
            name="双移动平均交叉",
            description=("快均线高于慢均线时持有，信号在收盘形成并于下一根 Bar 执行。"),
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "fast_window": 20,
                "slow_window": 100,
                "rebalance_mode": "interval",
                "rebalance_interval": 1,
                "price_add": 0.0,
            },
        ),
        DualMovingAverageStrategy,
        DualMovingAverageParameters,
    )


@cache
def _register_macd_cross() -> tuple[StrategyDefinition, type, type[BaseModel]]:
    """加载 macd_cross 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.macd_cross import (
        MacdCrossParameters,
        MacdCrossStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="macd_cross",
            name="MACD 交叉",
            description="MACD 线高于信号线时持有，可选择正零轴过滤。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "fast_window": 12,
                "slow_window": 26,
                "signal_window": 9,
                "require_positive_macd": False,
                "rebalance_interval": 1,
                "price_add": 0.0,
            },
        ),
        MacdCrossStrategy,
        MacdCrossParameters,
    )


@cache
def _register_time_series_momentum() -> tuple[
    StrategyDefinition, type, type[BaseModel]
]:
    """加载 time_series_momentum 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.time_series_momentum import (
        TimeSeriesMomentumParameters,
        TimeSeriesMomentumStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="time_series_momentum",
            name="时间序列动量",
            description="逐资产按自身历史收益方向决定是否持有。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "lookback": 60,
                "rebalance_interval": 5,
                "price_add": 0.0,
            },
        ),
        TimeSeriesMomentumStrategy,
        TimeSeriesMomentumParameters,
    )


@cache
def _register_donchian_breakout() -> tuple[StrategyDefinition, type, type[BaseModel]]:
    """加载 donchian_breakout 的定义、完整参数和执行实现。"""
    from qrs.strategy.implementations.donchian_breakout import (
        DonchianBreakoutParameters,
        DonchianBreakoutStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="donchian_breakout",
            backtest_engines=("vnpy",),
            name="Donchian 通道突破",
            description="突破先前高点入场，跌破先前低点退出。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "entry_window": 20,
                "exit_window": 10,
                "price_add": 0.0,
            },
        ),
        DonchianBreakoutStrategy,
        DonchianBreakoutParameters,
    )


@cache
def _register_short_term_reversal() -> tuple[StrategyDefinition, type, type[BaseModel]]:
    """加载 short_term_reversal 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.short_term_reversal import (
        ShortTermReversalParameters,
        ShortTermReversalStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="short_term_reversal",
            name="横截面短期反转",
            description="定期等权持有近期收益最弱的一组资产。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.REVERSION,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "lookback": 5,
                "bottom_fraction": 0.2,
                "rebalance_interval": 5,
                "price_add": 0.0,
            },
        ),
        ShortTermReversalStrategy,
        ShortTermReversalParameters,
    )


@cache
def _register_volatility_scaled_trend() -> tuple[
    StrategyDefinition, type, type[BaseModel]
]:
    """加载 volatility_scaled_trend 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies import volatility_scaled_trend

    return (
        StrategyDefinition(
            strategy_id="volatility_scaled_trend",
            name="趋势过滤与波动率缩放",
            description=(
                "双均线筛选上升趋势资产，按各资产历史波动率的倒数分配权重，"
                "归一化至配置的总敞口；有效资产为空时持有现金。"
                "该规则分散高波动资产的权重，不控制组合的目标波动率。"
            ),
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "fast_window": 20,
                "slow_window": 100,
                "volatility_window": 20,
                "rebalance_interval": 5,
                "price_add": 0.0,
            },
        ),
        volatility_scaled_trend.VolatilityScaledTrendStrategy,
        volatility_scaled_trend.VolatilityScaledTrendParameters,
    )


@cache
def _register_allocated_momentum() -> tuple[StrategyDefinition, type, type[BaseModel]]:
    """加载 allocated_momentum 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.allocated_momentum import (
        AllocatedMomentumParameters,
        AllocatedMomentumStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="allocated_momentum",
            name="动量信号与多方法资产配置",
            description="固定动量选股信号，滚动比较六种资产配置方法。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.TREND,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "lookback": 60,
                "top_fraction": 0.3,
                "estimation_window": 60,
                "rebalance_interval": 20,
                "allocation_method": "equal_weight",
                "max_weight": 1.0,
                "transaction_cost": 0.0005,
                "price_add": 0.0,
            },
        ),
        AllocatedMomentumStrategy,
        AllocatedMomentumParameters,
    )


@cache
def _register_equal_strategy_combination() -> tuple[
    StrategyDefinition, type, type[BaseModel]
]:
    """加载 equal_strategy_combination 的定义、完整参数和执行实现。"""
    from qrs.experiment.backtest.engines.vnpy.strategies import (
        equal_strategy_combination,
    )

    return (
        StrategyDefinition(
            strategy_id="equal_strategy_combination",
            name="动量与趋势等预算策略组合",
            description="以单层 VN.py 生命周期合成两个纯决策组件的目标权重。",
            strategy_functional_kind=StrategyFunctionalKind.COMPOSITE,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "momentum_lookback": 60,
                "fast_window": 20,
                "slow_window": 100,
                "momentum_budget": 0.5,
                "trend_budget": 0.5,
                "rebalance_interval": 5,
                "price_add": 0.0,
            },
        ),
        equal_strategy_combination.EqualStrategyCombinationStrategy,
        equal_strategy_combination.EqualStrategyCombinationParameters,
    )


@cache
def _register_multi_factor_rank() -> tuple[StrategyDefinition, type, type[BaseModel]]:
    """加载 multi_factor_rank 的定义、完整参数和执行实现。"""
    from qrs.strategy.implementations.multi_factor_rank import (
        MultiFactorRankParameters,
        MultiFactorRankStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="multi_factor_rank",
            name="动量、趋势与低波动多因子排名",
            description="动量与低波动可搭配趋势，按截面排名或标准分合成，支持等权、滚动权重和调仓缓冲。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.PREMIA,
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["1d"],
                modes=[RunMode.BACKTEST, RunMode.PAPER],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={
                "momentum_window": 60,
                "trend_window": 100,
                "volatility_window": 20,
                "top_fraction": 0.3,
                "rebalance_interval": 20,
                "price_add": 0.0,
            },
        ),
        MultiFactorRankStrategy,
        MultiFactorRankParameters,
    )


def _register_binance_spot_rank():
    """登记固定范围、完整网格、无借币的现货排名配方。"""
    from qrs.strategy.implementations.multi_factor_rank import (
        SpotRankParameters,
        SpotRankStrategy,
    )

    return (
        StrategyDefinition(
            strategy_id="binance_spot_rank",
            name="Binance 现货截面排名",
            description="按收盘价做动量低波动排名，支持 4h（1h 聚合）。缺行情停算。",
            strategy_functional_kind=StrategyFunctionalKind.INDEPENDENT,
            strategy_business_family=StrategyBusinessFamily.PREMIA,
            compatibility=StrategyCompatibility(
                markets=["spot"],
                asset_types=["crypto"],
                frequencies=["1h", "1d"],
                modes=[RunMode.BACKTEST, RunMode.PAPER],
            ),
            data_requirements=["open", "high", "low", "close", "volume"],
            default_parameters={},
        ),
        SpotRankStrategy,
        SpotRankParameters,
    )


STRATEGIES: dict[
    str, Callable[[], tuple[StrategyDefinition, type, type[BaseModel]]]
] = {
    "equal_weight_buy_hold": _register_equal_weight_buy_hold,
    "cross_sectional_momentum": _register_cross_sectional_momentum,
    "moving_average_trend": _register_moving_average_trend,
    "dual_moving_average": _register_dual_moving_average,
    "macd_cross": _register_macd_cross,
    "time_series_momentum": _register_time_series_momentum,
    "donchian_breakout": _register_donchian_breakout,
    "short_term_reversal": _register_short_term_reversal,
    "volatility_scaled_trend": _register_volatility_scaled_trend,
    "allocated_momentum": _register_allocated_momentum,
    "equal_strategy_combination": _register_equal_strategy_combination,
    "multi_factor_rank": _register_multi_factor_rank,
    "binance_spot_rank": _register_binance_spot_rank,
}


def list_strategies(settings=None) -> list[StrategyDefinition]:
    """按本机登记文件身份缓存定义；实验与运行计数仍每次查询。"""
    settings = settings or get_settings()
    path = settings.storage_root / "mt5_strategies.json"
    if path.is_file():
        stat = path.stat()
        identity = (
            str(path),
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )
    else:
        identity = (str(path),)
    catalog = Path(__file__).with_name("catalog.json")
    identity += (file_identity(catalog), file_identity(Path(__file__)))
    from qrs.storage.workspace_sources import records

    plugins = records(settings, "qrs.strategy_plugins")
    if overlap := plugins.keys() & (
        STRATEGIES.keys() | mt5_registrations(settings).keys()
    ):
        raise ValueError(f"插件策略身份冲突: {sorted(overlap)}")
    return [
        *_strategy_definitions(identity, tuple(STRATEGIES.items())),
        *(
            StrategyDefinition.model_validate(row["plugin"]["definition"])
            for row in plugins.values()
        ),
    ]


@lru_cache(maxsize=4)
def _strategy_definitions(
    identity: tuple[object, ...], factories: tuple[tuple[str, Any], ...]
) -> tuple[StrategyDefinition, ...]:
    """复用原有登记解析，文件或内置注册变化时重新校验全部定义。"""
    local = mt5_registrations(path=Path(identity[0]))
    if overlaps := local.keys() & STRATEGIES.keys():
        raise ValueError(f"本机 MT5 策略与代码注册冲突: {sorted(overlaps)}")
    catalog = _catalog()
    entries = {item["strategy_id"]: item for item in catalog["definitions"]}
    definitions = [
        StrategyDefinition.model_validate(entries[strategy_id])
        if strategy_id in entries
        and catalog["factories"].get(strategy_id) == factory.__name__
        else get_strategy(strategy_id)[0]
        for strategy_id, factory in factories
    ]
    definitions.extend(item.definition for item in local.values())
    return tuple(
        sorted(
            definitions,
            key=lambda item: (
                item.strategy_functional_kind.value,
                item.strategy_business_family.value
                if item.strategy_business_family is not None
                else "",
                item.strategy_id,
            ),
        )
    )


class StrategyNotFoundError(ValueError):
    """表示当前代码注册表缺少策略，并兼容既有 ValueError 调用合同。"""


def _catalog() -> dict:
    """核对目录和注册源码的完整文件身份，不重复解析全部策略。"""
    path = Path(__file__).with_name("catalog.json")
    return _catalog_version(path, file_identity(path), file_identity(Path(__file__)))


@lru_cache(maxsize=4)
def _catalog_version(path: Path, identity: FileIdentity, source: FileIdentity) -> dict:
    """同一源码及目录只验摘要一次，变动期间明确失败。"""
    catalog = read_json(path)
    if (
        catalog["registry_sha256"] != sha256_file(Path(__file__))
        or file_identity(path) != identity
        or file_identity(Path(__file__)) != source
    ):
        raise ValueError("策略目录与源码不一致，请重新生成目录")
    return catalog


def strategy_descriptor(
    strategy_id: str, settings=None
) -> tuple[StrategyDefinition, dict]:
    """从源码校验过的目录读取定义与参数说明，查询不加载可选执行引擎。"""
    catalog = _catalog()
    if (
        strategy_id in STRATEGIES
        and catalog["factories"].get(strategy_id) == STRATEGIES[strategy_id].__name__
    ):
        definition = next(
            item
            for item in catalog["definitions"]
            if item["strategy_id"] == strategy_id
        )
        return StrategyDefinition.model_validate(definition), deepcopy(
            catalog["parameter_schemas"][strategy_id]
        )
    from qrs.storage.workspace_sources import records

    row = records(
        settings or get_settings(), "qrs.strategy_plugins", names={strategy_id}
    ).get(strategy_id)
    if row:
        return StrategyDefinition.model_validate(row["plugin"]["definition"]), row[
            "plugin"
        ]["parameter_schema"]
    native = mt5_registrations(settings).get(strategy_id)
    if native is not None:
        return native.definition, native.parameter_schema()
    if strategy_id not in STRATEGIES:
        raise StrategyNotFoundError(f"未知 strategy_id: {strategy_id}")
    definition, _, parameters = get_strategy(strategy_id)
    return definition, parameters.model_json_schema()


def get_strategy(strategy_id: str) -> tuple[StrategyDefinition, type, type[BaseModel]]:
    """按稳定 ID 获取策略，未知 ID 会明确失败。"""
    from qrs.plugins import load_plugin, plugin_entries

    if strategy_id in plugin_entries("qrs.strategy_plugins"):
        if strategy_id in STRATEGIES or strategy_id in mt5_registrations():
            raise ValueError(f"插件策略身份冲突: {strategy_id}")
        registration = load_plugin("qrs.strategy_plugins", strategy_id)
        if registration[0].strategy_id != strategy_id:
            raise ValueError("策略插件返回身份与入口名称不一致")
        validate_parameter_descriptions(registration[2])
        return registration
    try:
        factory = STRATEGIES[strategy_id]
    except KeyError as exc:
        item = mt5_registrations().get(strategy_id)
        if item is None:
            raise StrategyNotFoundError(f"未知 strategy_id: {strategy_id}") from exc
        registration = item.registration()
    else:
        try:
            registration = factory()
        except ModuleNotFoundError as error:
            raise optional_import_error(error) from None
    validate_parameter_descriptions(registration[2])
    return registration


def validate_parameters(strategy_id: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """用策略专属 Pydantic 模型解析并返回完整参数。"""
    _, _, parameter_model = get_strategy(strategy_id)
    validated = parameter_model.model_validate(parameters)
    return validated.model_dump(mode="json")


def strategy_read_descriptor(settings, strategy_id: str):
    """读取当前或已归档插件定义，观察页面不执行缺失的策略工厂。"""
    from qrs.storage.plugin_snapshots import frozen_strategy_descriptor
    from qrs.storage.sqlite_index import SQLiteIndex

    try:
        return strategy_descriptor(strategy_id, settings)
    except StrategyNotFoundError:
        rows = SQLiteIndex(settings)._rows(
            "SELECT path FROM experiments WHERE strategy_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (strategy_id,),
        )
        if rows:
            descriptor = frozen_strategy_descriptor(
                settings, Path(rows[0]["path"]), strategy_id
            )
            if descriptor is not None:
                return StrategyDefinition.model_validate(descriptor[0]), descriptor[1]
        raise
