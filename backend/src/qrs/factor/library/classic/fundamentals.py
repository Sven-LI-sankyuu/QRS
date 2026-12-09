"""定义20项经典因子的经济假设、固定口径与纯计算，共享已有价格公式。

时点财务、基准和股数由调用方显式对齐；当前季盈利保持当前季单位，
同比资产必须来自同一财政期间的已公开上年事实，禁止以交易日偏移替代。
"""

from __future__ import annotations

from functools import partial

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)

from .liquidity import TurnoverParameters, compute_amihud_illiquidity
from .momentum import momentum_series
from .moving_average import moving_average_distance_series
from .volatility import volatility_series

# 名称、公式、经济假设、方向、预热、必需字段、主题。
CLASSIC_FACTORS = {
    "classic_mom_12_1": (
        "12-1月动量",
        "close[t-21]/close[t-252]-1",
        "信息扩散缓慢可能使中期趋势延续；跳过近期反转",
        1,
        252,
        ["close"],
        "trend",
    ),
    "classic_mom_6_1": (
        "6-1月动量",
        "close[t-21]/close[t-126]-1",
        "中期价格强弱可能持续；震荡行情可能反复失效",
        1,
        126,
        ["close"],
        "trend",
    ),
    "classic_high_52w": (
        "52周高点距离",
        "close/max(close,252)-1",
        "接近历史高点可能反映价格锚定后的信息调整",
        1,
        251,
        ["close"],
        "trend",
    ),
    "classic_ma_trend": (
        "均线趋势强度",
        "close/mean(close,60)-1",
        "价格偏离中期均线可描述趋势；反转时风险较高",
        1,
        59,
        ["close"],
        "trend",
    ),
    "classic_rev_5d": (
        "5日短期反转",
        "-(close/Delay(close,5)-1)",
        "短期流动性冲击可能随后修复；信息冲击可能持续",
        1,
        5,
        ["close"],
        "reversal",
    ),
    "classic_rev_20d": (
        "20日短期反转",
        "-(close/Delay(close,20)-1)",
        "近期价格压力可能均值回归；趋势阶段可能失效",
        1,
        20,
        ["close"],
        "reversal",
    ),
    "classic_vol_20d": (
        "20日实现波动率",
        "std(return,20,ddof=1)*sqrt(252)",
        "低波动异象可能来自杠杆限制；并非收益保证",
        -1,
        20,
        ["close"],
        "volatility",
    ),
    "classic_idio_vol_60d": (
        "60日特质波动率",
        "std(OLS_residual(return~1+market),60)*sqrt(252)",
        "无法由市场解释的波动刻画特质风险",
        -1,
        60,
        ["close", "benchmark_close"],
        "volatility",
    ),
    "classic_downside_vol": (
        "60日下行波动率",
        "sqrt(mean(min(return,0)^2,60))*sqrt(252)",
        "下行收益的均方根刻画损失风险",
        -1,
        60,
        ["close"],
        "volatility",
    ),
    "classic_beta": (
        "60日市场Beta",
        "cov(return,market,60)/var(market,60)",
        "市场敏感度衡量系统风险暴露；低Beta可作风险特征",
        -1,
        60,
        ["close", "benchmark_close"],
        "volatility",
    ),
    "classic_amihud": (
        "Amihud非流动性",
        "mean(abs(return)/(raw_close*raw_volume),20)*1e6",
        "单位成交额引发的价格变化近似交易困难程度",
        -1,
        20,
        ["close", "raw_close", "raw_volume"],
        "liquidity",
    ),
    "classic_turnover_anomaly": (
        "20对120日换手异常",
        "mean(raw_volume/shares,20)/mean(raw_volume/shares,120)-1",
        "近期换手相对长期增加可能反映信息或交易需求",
        1,
        119,
        ["raw_volume", "shares"],
        "liquidity",
    ),
    "classic_price_volume_corr": (
        "20日价量相关性",
        "corr(return,volume_change,20)",
        "收益与成交量变化共振可刻画交易活动驱动",
        1,
        20,
        ["close", "raw_volume"],
        "liquidity",
    ),
    "classic_intraday_range": (
        "20日日内振幅比率",
        "mean((high-low)/close,20)",
        "较大振幅提示日内不确定性和交易摩擦",
        -1,
        19,
        ["high", "low", "close"],
        "volatility",
    ),
    "classic_bm_proxy": (
        "账面市值比代理",
        "equity/market_cap",
        "较高账面价值相对价格可能反映低估或经营风险",
        1,
        0,
        ["equity", "market_cap"],
        "value",
    ),
    "classic_earnings_yield": (
        "盈利收益率",
        "net_income/market_cap",
        "较高盈利相对价格可表达估值补偿；冻结盈利期间口径",
        1,
        0,
        ["net_income", "market_cap"],
        "value",
    ),
    "classic_sales_yield": (
        "营收市值比",
        "revenue/market_cap",
        "较高销售相对价格可能表达低估；利润率差异需另查",
        1,
        0,
        ["revenue", "market_cap"],
        "value",
    ),
    "classic_roe": (
        "净资产收益率",
        "net_income/equity",
        "相同期间的盈利相对净资产刻画经营质量",
        1,
        0,
        ["net_income", "equity"],
        "quality",
    ),
    "classic_roa": (
        "资产收益率",
        "net_income/assets",
        "相同期间的盈利相对总资产刻画经营效率",
        1,
        0,
        ["net_income", "assets"],
        "quality",
    ),
    "classic_asset_growth": (
        "同比资产增长率",
        "assets/assets_prior_year-1",
        "资产低扩张异象可能来自过度投资；同比财政期间须匹配",
        -1,
        0,
        ["assets", "assets_prior_year"],
        "growth",
    ),
}


class ClassicParameters(BaseModel):
    """固定经典基准口径，拒绝未实现参数；调窗使用对应原生公式。"""

    model_config = ConfigDict(extra="forbid")


def _risk_series(frame: pd.DataFrame, factor_id: str) -> pd.Series:
    """同一过去窗口拟合市场模型，特质波动使用该窗口自身残差。"""
    returns = frame.close.pct_change(fill_method=None)
    if factor_id == "classic_downside_vol":
        return returns.clip(upper=0).pow(2).rolling(60, min_periods=60).mean().pow(
            0.5
        ) * np.sqrt(252)
    market = frame.benchmark_close.pct_change(fill_method=None)
    covariance = returns.rolling(60, min_periods=60).cov(market)
    variance = market.rolling(60, min_periods=60).var()
    beta = covariance / variance.where(variance > 0)
    if factor_id == "classic_beta":
        return beta
    residual_variance = returns.rolling(60, min_periods=60).var() - covariance * beta
    return residual_variance.clip(lower=0).pow(0.5) * np.sqrt(252)


def compute_classic(
    factor_id: str,
    frames: dict[str, pd.DataFrame],
    parameters: BaseModel,
    context: FactorContext,
) -> pd.DataFrame:
    """计算固定口径经典因子，已有动量、波动、均线和非流动性公式直接复用。"""
    ClassicParameters.model_validate(parameters.model_dump())
    if factor_id == "classic_amihud":
        result = compute_amihud_illiquidity(
            frames, TurnoverParameters(window=20), context
        )
        for key in ("factor_id", "factor_key", "output_key"):
            result[key] = factor_id
        return result
    values = {}
    for symbol, frame in frames.items():
        f = validate_input_frame(
            frame, symbol, ["date", *CLASSIC_FACTORS[factor_id][5]]
        )
        if factor_id.startswith("classic_mom_"):
            value = momentum_series(
                f.close, 252 if factor_id.endswith("12_1") else 126, 21
            )
        elif factor_id.startswith("classic_rev_"):
            value = -momentum_series(f.close, 5 if factor_id.endswith("5d") else 20)
        elif factor_id == "classic_high_52w":
            value = f.close / f.close.rolling(252, min_periods=252).max() - 1
        elif factor_id == "classic_ma_trend":
            value = moving_average_distance_series(f.close, 60)
        elif factor_id == "classic_vol_20d":
            value = volatility_series(f.close, 20)
        elif factor_id in {
            "classic_idio_vol_60d",
            "classic_downside_vol",
            "classic_beta",
        }:
            value = _risk_series(f, factor_id)
        elif factor_id == "classic_turnover_anomaly":
            turnover = f.raw_volume / f.shares.where(f.shares > 0)
            value = (
                turnover.rolling(20, min_periods=20).mean()
                / turnover.rolling(120, min_periods=120).mean().replace(0, np.nan)
                - 1
            )
        elif factor_id == "classic_price_volume_corr":
            from qrs.factor.engine.expression import evaluate_expression

            panels = {
                "close": f[["close"]].rename(columns={"close": symbol}),
                "volume": f[["raw_volume"]].rename(columns={"raw_volume": symbol}),
            }
            value = evaluate_expression(
                "TsCorr(close/Delay(close,1)-1, volume/Delay(volume,1)-1, 20)", panels
            )[symbol]
        elif factor_id == "classic_intraday_range":
            value = ((f.high - f.low) / f.close).rolling(20, min_periods=20).mean()
        else:
            numerator, denominator = {
                "classic_bm_proxy": ("equity", "market_cap"),
                "classic_earnings_yield": ("net_income", "market_cap"),
                "classic_sales_yield": ("revenue", "market_cap"),
                "classic_roe": ("net_income", "equity"),
                "classic_roa": ("net_income", "assets"),
                "classic_asset_growth": ("assets", "assets_prior_year"),
            }[factor_id]
            value = f[numerator] / f[denominator].where(f[denominator] > 0)
            if factor_id == "classic_asset_growth":
                value = value - 1
        values[instrument_id_for_frame(f, symbol)] = pd.DataFrame(
            {"date": f.date, "value": value}
        )
    return build_factor_frame(factor_id, values, context)


def classic_registrations():
    """在唯一状态型目录登记共享入口，公式元数据只维护一份。"""
    from qrs.factor.definition.base import (
        FactorDefinition,
        FactorDirection,
        FactorRegistration,
        FactorTags,
    )

    output = {}
    for key, (
        name,
        formula,
        hypothesis,
        direction,
        warmup,
        requirements,
        theme,
    ) in CLASSIC_FACTORS.items():
        financial = any(
            column in requirements
            for column in ("equity", "net_income", "assets", "revenue")
        )
        definition = FactorDefinition(
            primary_kind="state",
            default_parameters={},
            factor_id=key,
            name=name,
            description=(
                f"{hypothesis}。\n\n固定公式为 {formula}。"
                "输入仅使用决策时已公开事实，缺少完整窗口或必需财务数据时保留缺失；"
                "统计关系需在独立样本与费用条件下验证。"
            ),
            formula=formula,
            direction=FactorDirection.POSITIVE
            if direction > 0
            else FactorDirection.NEGATIVE,
            tags=FactorTags(
                source=["financial", "market"] if financial else ["market"],
                theme=[theme],
                method=["rolling"],
            ),
            data_requirements=["date", *requirements],
            field_units={
                column: (
                    "adjusted_price"
                    if column in {"close", "high", "low", "benchmark_close"}
                    else "raw_price"
                    if column == "raw_close"
                    else "shares"
                    if column in {"raw_volume", "shares"}
                    else "reporting_currency"
                )
                for column in requirements
            },
            output_unit="annualized_ratio" if "vol" in key else "ratio",
            time_rule="完整历史窗口及当日已公开输入；财务收益保持输入申报期间，资产同比严格匹配财政期间；不访问网络",
            module_path=__name__,
            source_metadata={
                "catalog": "classic20",
                "language": "python",
                "execution_backends": ["numpy_f64"],
            },
        )
        output[key] = FactorRegistration(
            definition=definition,
            parameter_model=ClassicParameters,
            compute=partial(compute_classic, key),
            warmup=partial(_fixed_warmup, warmup),
        )
    return output


def _fixed_warmup(count: int, parameters: BaseModel) -> int:
    """返回固定基准公式的完整历史观测要求。"""
    return count
