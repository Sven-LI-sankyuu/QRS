"""窄接入 VN.py Alpha 数值算子与 Alphalens 统计，不加载模型或交易引擎。

VN.py 4.4.0 的包入口会导入模型与交易模块，故按原文件位置加载独立算子包；
源码保持原样，计算仅开放已对账的动量、样本波动率和预计算标签统计。
"""

from __future__ import annotations

import importlib
import importlib.metadata
import sys
from functools import cache
from types import ModuleType
from typing import Any

import pandas as pd

from qrs.optional_dependencies import require_optional


@cache
def _alpha_utility() -> ModuleType:
    """加载固定版本官方算子文件，避免包入口强制加载模型依赖。"""
    require_optional("vnpy", "vnpy", "polars")
    if importlib.metadata.version("vnpy") != "4.4.0":
        raise RuntimeError("Alpha 适配仅验收 VN.py 4.4.0")
    directory = importlib.metadata.distribution("vnpy").locate_file(
        "vnpy/alpha/dataset"
    )
    namespace = "_quant_vnpy_alpha_dataset"
    package = ModuleType(namespace)
    package.__path__ = [str(directory)]
    sys.modules[namespace] = package
    return importlib.import_module(namespace + ".utility")


def alpha_series(
    prices: pd.Series, method: str, parameters: dict[str, Any]
) -> pd.Series:
    """经实际 Alpha 入口计算单资产序列，保持标准键与缺失值。"""
    require_optional("vnpy", "vnpy", "polars")
    import polars as pl

    utility = _alpha_utility()
    panel = pl.DataFrame(
        {
            "datetime": pd.date_range("2000-01-01", periods=len(prices)).to_numpy(),
            "vt_symbol": ["series"] * len(prices),
            "close": prices.astype(float).to_numpy(),
        }
    ).with_columns(pl.col("close").fill_nan(None))
    if method == "price_momentum":
        lookback = int(parameters["lookback"])
        skip = int(parameters.get("skip_recent", 0))
        expression = f"ts_delay(close, {skip}) / ts_delay(close, {lookback}) - 1"
        result = utility.calculate_by_expression(panel, expression)
    elif method == "rolling_volatility":
        from qrs.factor.library.classic.volatility import volatility_series

        def volatility(batch: pl.Series) -> pl.Series:
            """整个价格列共用逐窗算子，保持切片前后的原值一致。"""
            values = volatility_series(
                pd.Series(batch.to_numpy()),
                int(parameters["window"]),
                int(parameters["annualization_days"]),
            )
            return pl.Series(values.to_numpy(), nan_to_null=True)

        expression_volatility = pl.col("close").map_batches(
            volatility, return_dtype=pl.Float64
        )
        result = utility.calculate_by_polars(panel, expression_volatility)
    else:
        raise ValueError(f"未验收的 Alpha 方法: {method}")
    return pd.Series(result["data"].to_numpy(), index=prices.index, dtype=float)


def alphalens_period(
    values: pd.DataFrame, *, groups: pd.Series | None = None
) -> tuple[float, pd.DataFrame]:
    """传入完整预计算目标，读取 Spearman 及未去均值的组内等权统计。"""
    require_optional("research", "alphalens")
    from alphalens import performance

    dates = pd.to_datetime(values["date"], utc=True)
    index = pd.MultiIndex.from_arrays(
        [dates, values["instrument_id"]], names=["date", "asset"]
    )
    frame = pd.DataFrame(
        {"factor": values["value"].to_numpy(), "1D": values["label_value"].to_numpy()},
        index=index,
    )
    coefficient = performance.factor_information_coefficient(
        frame, group_adjust=False, by_group=False
    )
    rank_ic = float(coefficient["1D"].iloc[0])
    means = pd.DataFrame()
    if groups is not None:
        frame["factor_quantile"] = groups.to_numpy()
        means, _ = performance.mean_return_by_quantile(
            frame, by_date=True, by_group=False, demeaned=False, group_adjust=False
        )
    return rank_ic, means


def alpha_external_dataset(
    values: pd.DataFrame,
    train_period: tuple[str, str],
    valid_period: tuple[str, str],
    test_period: tuple[str, str],
) -> Any:
    """把已审计 raw 数值绑定到真实 AlphaDataset 外部特征入口。

    决策键转为无时区 UTC，原表继续保存观察、可用时间与状态；
    调用者可继续使用 AlphaDataset，项目标签和处理仍按自身冻结合同执行。
    """
    require_optional("vnpy", "vnpy", "polars")
    import polars as pl

    from qrs.data.assets.factor_frame import validate_factor_frame

    validate_factor_frame(values)
    if set(values["stage"]) != {"raw"}:
        raise ValueError("Alpha 外部结果入口只接受 raw 数值")
    _alpha_utility()
    root = "_quant_vnpy_alpha"
    directory = importlib.metadata.distribution("vnpy").locate_file("vnpy/alpha")
    if root not in sys.modules:
        package = ModuleType(root)
        package.__path__ = [str(directory)]
        sys.modules[root] = package
        child = ModuleType(root + ".dataset")
        child.__path__ = [str(directory / "dataset")]
        sys.modules[root + ".dataset"] = child
    template = importlib.import_module(root + ".dataset.template")
    keys = (
        values[["decision_at", "instrument_id"]]
        .drop_duplicates()
        .sort_values(["decision_at", "instrument_id"])
    )
    keys = keys.rename(
        columns={"decision_at": "datetime", "instrument_id": "vt_symbol"}
    )
    keys["datetime"] = pd.to_datetime(keys["datetime"], utc=True).dt.tz_localize(None)
    dataset = template.AlphaDataset(
        pl.from_pandas(keys), train_period, valid_period, test_period
    )
    for output, frame in values.groupby("output_key", sort=True):
        result = (
            frame[["decision_at", "instrument_id", "value"]]
            .rename(
                columns={
                    "decision_at": "datetime",
                    "instrument_id": "vt_symbol",
                    "value": "data",
                }
            )
            .copy()
        )
        result["datetime"] = pd.to_datetime(
            result["datetime"], utc=True
        ).dt.tz_localize(None)
        visible = frame["status"].isin(["valid", "confirmed_no_event"]) & (
            pd.to_datetime(frame["available_at"], utc=True)
            <= pd.to_datetime(frame["decision_at"], utc=True)
        )
        result["data"] = result["data"].where(visible)
        dataset.add_feature(str(output), result=pl.from_pandas(result))
    return dataset
