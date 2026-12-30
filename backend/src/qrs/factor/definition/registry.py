"""维护 Factor 注册表并集中执行元数据、参数和纯计算校验。"""

from __future__ import annotations

from functools import partial
from operator import attrgetter
from typing import Any

import pandas as pd
from pydantic import BaseModel

from qrs.contracts import validate_parameter_descriptions
from qrs.factor.library.catalogs import (
    registrations as _source_registrations,
)
from qrs.factor.library.classic import (
    expression,
    first_breakout,
    liquidity,
    model_prediction,
    momentum,
    sec_asset_growth,
    technical,
    volatility,
)
from qrs.factor.library.classic.fundamentals import classic_registrations

from .base import (
    FactorCompute,
    FactorContext,
    FactorDefinition,
    FactorDependencyScope,
    FactorDirection,
    FactorPrimaryKind,
    FactorRegistration,
    FactorTags,
    FactorValueDomain,
    FactorWarmup,
    instrument_id_for_frame,
    resolve_dependency_times,
    validate_factor_frame,
)

SOURCE_TAGS = {
    "market",
    "financial",
    "announcement",
    "trades",
    "order_book",
    "macro",
    "external",
}
THEME_TAGS = {
    "return",
    "trend",
    "reversal",
    "value",
    "quality",
    "growth",
    "volatility",
    "liquidity",
    "linkage",
}
METHOD_TAGS = {
    "rolling",
    "cross_sectional",
    "relative_group",
    "event_extraction",
    "intraday_aggregation",
    "model_prediction",
}


def _registration(
    factor_id: str,
    parameter_model: type[BaseModel],
    compute: FactorCompute,
    warmup: FactorWarmup,
    *,
    name: str,
    description: str,
    formula: str,
    direction: FactorDirection,
    requirements: list[str],
    defaults: dict[str, int | float | str | bool],
    themes: list[str],
    methods: list[str],
    units: dict[str, str],
    output_unit: str,
    primary_kind: FactorPrimaryKind = FactorPrimaryKind.STATE,
    source: list[str] | None = None,
    value_domain: FactorValueDomain = FactorValueDomain.CONTINUOUS,
    update_rule: str = "scheduled",
    time_rule: str = (
        "按冻结交易日历收盘视为可用；实际已记录的迟到时间从严处理，"
        "依赖窗口包含全部必需交易日"
    ),
) -> FactorRegistration:
    """把稳定身份与计算函数关联，独立校验输出语义和标签。"""
    implementation = compute.func if isinstance(compute, partial) else compute
    validate_parameter_descriptions(parameter_model)
    tags = FactorTags(source=source or ["market"], theme=themes, method=methods)
    unknown = {
        "source": sorted(set(tags.source) - SOURCE_TAGS),
        "theme": sorted(set(tags.theme) - THEME_TAGS),
        "method": sorted(set(tags.method) - METHOD_TAGS),
    }
    invalid = {key: value for key, value in unknown.items() if value}
    if invalid:
        raise RuntimeError(f"Factor {factor_id} 使用未知标签: {invalid}")
    definition = FactorDefinition(
        schema_version="3.0",
        factor_id=factor_id,
        name=name,
        description=description,
        formula=formula,
        direction=direction,
        primary_kind=primary_kind,
        tags=tags,
        update_rule=update_rule,
        dependency_scope=FactorDependencyScope.SINGLE_ASSET,
        value_domain=value_domain,
        data_requirements=requirements,
        field_units=units,
        output_unit=output_unit,
        time_rule=time_rule,
        default_parameters=defaults,
        module_path=implementation.__module__,
    )
    return FactorRegistration(
        definition=definition,
        parameter_model=parameter_model,
        compute=compute,
        warmup=warmup,
    )


FACTORS: dict[str, FactorRegistration] = {
    "sec_asset_growth": _registration(
        "sec_asset_growth",
        sec_asset_growth.ParameterModel,
        sec_asset_growth.compute,
        sec_asset_growth.warmup,
        name="已公开资产同比增长",
        description="""按历史决策时刻已公开的总资产计算同比增长，描述公司资产扩张速度。

数据层按精确财务版本选择当时可知的最新期间与上一年同期总资产，计算两者之比减一。实例冻结申报公开延迟、历史修订选择政策和最新期间年龄上限；缺少任一期事实时保留无值。

资产扩张可能来自经营增长、收购或融资，数值本身不保证更高股票收益。研究需另行指定对照、标签与样本，注意财务口径差异及当前成分股的样本偏差。""",
        formula="latest_known_assets / prior_year_same_period_assets - 1",
        direction=FactorDirection.UNKNOWN,
        requirements=["date", "sec_asset_growth"],
        defaults={"max_age_days": 180},
        themes=["growth"],
        methods=["rolling"],
        units={"sec_asset_growth": "decimal_ratio"},
        output_unit="decimal_ratio",
        source=["financial"],
        time_rule=(
            "按精确 SEC 修订版本，在决策时刻选择受理时间加一小时后已公开的事实；"
            "同比的两期事实均须可用，并遵守最新期间年龄和历史修订选择政策。"
        ),
    ),
    "price_momentum": _registration(
        "price_momentum",
        momentum.MomentumFactorParameters,
        momentum.compute_momentum_factor,
        attrgetter("lookback"),
        name="区间价格动量",
        description="""计算复权价格在指定交易日区间的收益率，用于描述过去价格强弱。

起点为当前交易日减lookback，终点为当前日减skip_recent，终点价格除以起点价格后减一。近期跳过窗口独立冻结，必须小于回看窗口；全部依赖可见后才输出。

持续强弱可能与趋势延续有关，较短期限也可能出现反转；短期反转实例对同一公式取反。方向和预测价值须按具体窗口、样本与成熟标签验证，不能从过去上涨直接推断未来收益。""",
        formula="close[t-skip_recent] / close[t-lookback] - 1",
        direction=FactorDirection.POSITIVE,
        requirements=["date", "close"],
        defaults={"lookback": 20, "skip_recent": 0},
        themes=["return", "trend"],
        methods=["rolling"],
        units={"close": "adjusted_price"},
        output_unit="ratio",
    ),
    "rolling_volatility": _registration(
        "rolling_volatility",
        volatility.VolatilityFactorParameters,
        volatility.compute_volatility_factor,
        attrgetter("window"),
        name="滚动年化波动率",
        description="""衡量历史日收益的离散程度，作为风险估计特征。

使用完整窗口的复权价格简单日收益，计算样本标准差（自由度1），再乘每年交易日数的平方根。window控制估计长度，annualization_days冻结年化口径；输出为小数年化波动率。

低值表示近期价格变化较平稳，可用于风险配置或低波动研究。该值不直接预测收益，短窗口、极端行情和波动状态变化都可能降低其对未来风险的代表性。""",
        formula="std(simple_return, window, ddof=1) * sqrt(annualization_days)",
        direction=FactorDirection.NEGATIVE,
        requirements=["date", "close"],
        defaults={"window": 20, "annualization_days": 252},
        themes=["volatility"],
        methods=["rolling"],
        units={"close": "adjusted_price"},
        output_unit="annualized_ratio",
    ),
    "relative_turnover": _registration(
        "relative_turnover",
        liquidity.TurnoverParameters,
        liquidity.compute_relative_turnover,
        attrgetter("window"),
        name="相对历史成交额",
        description="""衡量当前成交活动相对自身过去水平的变化。

当日成交额除以前window个完整交易日成交额均值后减一，历史均值排除当日。实例明确选择真实成交额或原始收盘价乘原始成交股数的代理口径，避免复权价格与原始成交量混用。

异常活动可能反映信息、交易需求或短暂冲击，未来收益方向需独立验证。代理值不能等同于逐笔成交额，拆股、零成交和窗口缺失需要按实际输入检查。""",
        formula="turnover[t] / mean(turnover[t-window:t-1]) - 1",
        direction=FactorDirection.UNKNOWN,
        requirements=["date", "raw_close", "raw_volume"],
        defaults={"window": 20, "turnover_source": "raw_price_times_raw_volume"},
        themes=["liquidity"],
        methods=["rolling"],
        units={
            "raw_close": "raw_price",
            "raw_volume": "shares",
            "turnover": "currency",
        },
        output_unit="ratio",
    ),
    "amihud_illiquidity": _registration(
        "amihud_illiquidity",
        liquidity.TurnoverParameters,
        liquidity.compute_amihud_illiquidity,
        attrgetter("window"),
        name="Amihud 非流动性",
        description="""用单位成交额对应的价格变动近似衡量非流动性。

绝对复权简单日收益除以声明口径的当日成交额，再对window个完整交易日求均值，乘一百万，输出每百万报价货币单位成交额对应的收益比例。成交额使用真实字段或原始价量乘积，实例冻结该选择。

较高值表示较少成交伴随较大价格变化，可能提示交易困难。该统计是日线代理，无法直接代表盘口价差或实际冲击成本；极端收益、低成交和样本缺失会影响解释。""",
        formula="mean(abs(close[t] / close[t-1] - 1) / turnover[t], window) * 1000000",
        direction=FactorDirection.NEGATIVE,
        requirements=["date", "close", "raw_close", "raw_volume"],
        defaults={"window": 20, "turnover_source": "raw_price_times_raw_volume"},
        themes=["liquidity"],
        methods=["rolling"],
        units={
            "close": "adjusted_price",
            "raw_close": "raw_price",
            "raw_volume": "shares",
            "turnover": "currency",
        },
        output_unit="ratio_per_million_currency",
    ),
    "first_breakout": _registration(
        "first_breakout",
        first_breakout.ParameterModel,
        first_breakout.compute,
        first_breakout.warmup,
        name="首次向上突破",
        description="""记录价格首次进入向上突破状态的事件，供事件研究使用。

当前收盘价超过此前lookback个交易日最高收盘价，且上一日尚未超过它自身此前窗口最高收盘价时记1；连续突破与未突破记0。两个观察窗口都必须完整并在决策时可见。

事件可能表示趋势开始，也可能是短暂噪声。未来收益方向、事件密度和有效期须在具体研究中冻结；窗口改变会改变事件频率，不能直接把发生事件视为应当买入。""",
        formula="(close[t] > prior_max[t]) and (close[t-1] <= prior_max[t-1])",
        direction=FactorDirection.POSITIVE,
        requirements=["date", "close"],
        defaults={"lookback": 20},
        themes=["trend"],
        methods=["event_extraction"],
        units={"close": "adjusted_price"},
        output_unit="binary_event",
        primary_kind=FactorPrimaryKind.EVENT,
        value_domain=FactorValueDomain.BINARY,
        update_rule="on_complete_daily_bar",
    ),
}


for _key, _name, _formula in [
    (
        "lorentzian",
        "Lorentzian 原默认队列分数",
        "sum(original_persistent_queue_8_reverse_past4_labels)",
    ),
    (
        "squeeze_momentum",
        "Squeeze 动量",
        "linreg(close-((HH20+LL20)/2+SMA20)/2,20)/ATR22",
    ),
    ("ut_bot", "UT Bot 止损距离", "(close-UT_stop(ATR10,1))/ATR10"),
    ("supertrend", "SuperTrend 趋势距离", "(close-SuperTrend(ATR10,3))/ATR10"),
    ("halftrend", "HalfTrend 趋势距离", "(close-HalfTrend(amplitude=2))/ATR100"),
    ("chandelier", "Chandelier 退出距离", "(close-CE(close_extrema22,ATR22,3))/ATR22"),
    ("zlsma", "ZLSMA 低滞后趋势距离", "close/(2*LSMA32-LSMA32(LSMA32))-1"),
    (
        "wavetrend",
        "WaveTrend 平滑动量",
        "EMA21((HLC3-EMA10(HLC3))/(0.015*EMA10(abs(HLC3-EMA10(HLC3)))))/100",
    ),
]:
    _id = f"tv_{_key}"
    FACTORS[_id] = _registration(
        _id,
        technical.FixedTechnicalParameters,
        partial(technical.compute_technical, _id),
        technical.technical_warmup,
        name=_name,
        description=(
            "TradingView 公开公式的日线数值研究；固定默认窗口和199根预热，"
            "交易规则由策略另行冻结。\n\n"
            f"当前输出定义为 {_formula}。公式中的 ATR 是平均真实波动幅度，"
            "EMA 是指数移动平均，SMA 是简单移动平均，LSMA 是最小二乘移动平均；"
            "数字表示冻结窗口，HLC3 为最高、最低和收盘价的均值，"
            "HH/LL 为窗口最高/最低价。递归状态使用冻结起点以来完整历史。\n\n"
            "这些值描述价格趋势、动量或价格相对止损线的位置，"
            "自身不生成交易。缺失行情、初始化长度及市场状态会影响数值；"
            "预测关系与费用后的交易价值需要另行冻结实验验证。"
        ),
        formula=_formula,
        direction=FactorDirection.UNKNOWN,
        requirements=["date", "open", "high", "low", "close"],
        defaults={},
        themes=["trend"],
        methods=["rolling"],
        units={key: "adjusted_price" for key in ["open", "high", "low", "close"]},
        output_unit="dimensionless_score" if _key == "lorentzian" else "ratio",
        update_rule="recursive_history",
        time_rule="按冻结交易日历收盘及真实迟到记录确定可用时刻；递归状态依赖冻结起点以来完整行情前缀，199根预热仅控制有效输出起点。",
    )


FACTORS.update(classic_registrations())
FACTORS["expression"] = _registration(
    "expression",
    expression.ParameterModel,
    expression.compute,
    expression.warmup,
    name="安全面板表达式",
    description="显式冻结QRS、Qlib或AlphaGen方言，在统一二维面板上纯计算；只允许过去窗口，缺少输入明确失败。",
    formula="frozen canonical panel AST",
    direction=FactorDirection.UNKNOWN,
    requirements=["date", "close"],
    defaults={},
    themes=["return"],
    methods=["rolling", "cross_sectional"],
    units={"close": "adjusted_price"},
    output_unit="expression_defined",
    update_rule="recursive_history",
)

FACTORS.update(_source_registrations())

FACTORS["model_prediction"] = _registration(
    "model_prediction",
    model_prediction.ParameterModel,
    model_prediction.compute,
    model_prediction.warmup,
    name="冻结模型预测",
    description=(
        "消费不可变 Run 模型工件的逐日预测分数；模型实际可用后方可推断，"
        "来源摘要逐行保存，标签和特征口径由所属实验冻结。"
    ),
    formula="frozen_model(frozen_feature_order)",
    direction=FactorDirection.UNKNOWN,
    requirements=[
        "date",
        "model_score",
        "model_available_at",
        "model_artifact_sha256",
        "available_at",
    ],
    defaults={},
    themes=["return"],
    methods=["model_prediction"],
    source=["external"],
    units={
        "model_score": "label_unit",
        "model_available_at": "UTC timestamp",
        "model_artifact_sha256": "SHA-256",
    },
    output_unit="label_unit",
    time_rule="真实模型可用时刻和输入可知时刻共同约束推断。",
)


def list_factors(settings=None) -> list[FactorDefinition]:
    """返回按稳定 ID 排序的全部 Factor 定义。"""
    for registration in FACTORS.values():
        validate_parameter_descriptions(registration.parameter_model)
    from qrs.config import get_settings
    from qrs.storage.workspace_sources import records

    plugins = records(settings or get_settings(), "qrs.factor_plugins")
    if overlap := plugins.keys() & FACTORS.keys():
        raise ValueError(f"插件因子身份冲突: {sorted(overlap)}")
    return [
        *[FACTORS[key].definition for key in sorted(FACTORS)],
        *(
            FactorDefinition.model_validate(row["plugin"]["definition"])
            for row in plugins.values()
        ),
    ]


def factor_descriptor(settings, name):
    """读取已发布的参数结构与定义，查询路径不调用用户工厂。"""
    from qrs.storage.workspace_sources import records

    row = records(settings, "qrs.factor_plugins").get(name)
    if row:
        return FactorDefinition.model_validate(row["plugin"]["definition"]), row[
            "plugin"
        ]["parameter_schema"]
    if name not in FACTORS:
        raise ValueError(f"未知 factor_id: {name}")
    reg = FACTORS[name]
    return reg.definition, reg.parameter_model.model_json_schema()


def get_factor(factor_id: str) -> FactorRegistration:
    """按稳定 ID 获取 Factor，未知 ID 会明确失败。"""
    from qrs.plugins import load_plugin, plugin_entries

    if factor_id in plugin_entries("qrs.factor_plugins"):
        if factor_id in FACTORS:
            raise ValueError(f"插件因子身份冲突: {factor_id}")
        registration = load_plugin("qrs.factor_plugins", factor_id)
        if not isinstance(registration, FactorRegistration):
            raise TypeError("因子插件必须返回 FactorRegistration")
        if registration.definition.factor_id != factor_id:
            raise ValueError("因子插件返回身份与入口名称不一致")
        validate_parameter_descriptions(registration.parameter_model)
        return registration
    try:
        registration = FACTORS[factor_id]
    except KeyError as exc:
        raise ValueError(f"未知 factor_id: {factor_id}") from exc
    validate_parameter_descriptions(registration.parameter_model)
    return registration


def validate_factor_parameters(factor_id: str, parameters: dict[str, Any]) -> BaseModel:
    """合并默认值并使用公式专属 Pydantic 模型严格校验。"""
    registration = get_factor(factor_id)
    merged = {**registration.definition.default_parameters, **parameters}
    return registration.parameter_model.model_validate(merged)


def factor_warmup(factor_id: str, parameters: dict[str, Any] | None = None) -> int:
    """返回指定参数实例需要跳过的原生观测数量。"""
    registration = get_factor(factor_id)
    parsed = validate_factor_parameters(factor_id, parameters or {})
    return int(registration.warmup(parsed))


def compute_factor(
    factor_id: str,
    frames: dict[str, pd.DataFrame],
    context: FactorContext,
    parameters: dict[str, Any] | None = None,
    *,
    factor_key: str | None = None,
) -> pd.DataFrame:
    """校验参数并执行一项已注册 Factor 的纯计算。"""
    registration = get_factor(factor_id)
    parsed = validate_factor_parameters(factor_id, parameters or {})
    result = registration.compute(frames, parsed, context).copy()
    if "linear_recipe" in registration.definition.source_metadata:
        if factor_key is not None:
            result["factor_key"] = result["output_key"] = factor_key
        validate_factor_frame(result)
        return result
    timing_parts: list[pd.DataFrame] = []
    dependency_window = int(registration.warmup(parsed)) + 1
    for symbol, frame in frames.items():
        timing = resolve_dependency_times(
            frame,
            symbol,
            context,
            len(frame)
            if registration.definition.update_rule == "recursive_history"
            else dependency_window,
        ).copy()
        timing["instrument_id"] = instrument_id_for_frame(frame, symbol)
        timing_parts.append(timing)
    if not timing_parts:
        raise ValueError(f"Factor {factor_id} 没有输入品种")
    timing = pd.concat(timing_parts, ignore_index=True)
    result = result.drop(columns=["observed_at", "available_at"]).merge(
        timing,
        on=["date", "instrument_id"],
        how="left",
        validate="one_to_one",
    )
    if factor_id == "expression" or registration.definition.source_library:
        # 面板表达式允许横截面与时序交替嵌套，完整前缀的最晚时刻是保守可见边界。
        for column in ("observed_at", "available_at"):
            clocks = timing.groupby("date")[column].max().sort_index().cummax()
            result[column] = pd.to_datetime(result.date.map(clocks), utc=True)
    if result[["observed_at", "available_at"]].isna().any().any():
        raise ValueError(f"Factor {factor_id} 无法映射实际输入时间")
    if factor_key is not None:
        result["factor_key"] = factor_key
        result["output_key"] = factor_key
    validate_factor_frame(result)
    return result
