"""用可手算的小截面检查登记、展开、独立计算和拒绝条件。"""

from datetime import time

import pandas as pd
import pytest

from qrs.factor.definition.base import FactorContext, FactorDependencyScope
from qrs.factor.definition.linear import expand_linear, linear_factor
from qrs.factor.definition.registry import FACTORS, compute_factor
from qrs.factor.library.classic.volatility import volatility_series


def term(period, weight=0.5):
    """生成动量排名输入。"""
    return dict(
        factor_id="price_momentum",
        parameters=dict(lookback=period),
        processing=dict(normalization="rank"),
        weight=weight,
    )


def recipe(key, inputs, *, warmup=3, unit="percentile", frequency="1d"):
    """以固定登记身份声明时间和单位。"""
    definition = FACTORS["price_momentum"].definition.model_copy(
        update=dict(
            factor_id=key,
            default_parameters={},
            output_unit=unit,
            input_frequency=frequency,
            output_frequency=frequency,
            dependency_scope=FactorDependencyScope.CROSS_ASSET,
        )
    )
    return linear_factor(definition, inputs, warmup)


def test_nested_score(monkeypatch):
    """四个收盘，短期涨幅 A 高、长期 B 高。合成时不对并列的中间值再排名。"""
    mid = recipe("mid", dict(short=term(2), long=term(3)))
    end = recipe("end", dict(mid=dict(factor_id="mid", weight=0.5), short=term(2)))
    for key, item in (("mid", mid), ("end", end)):
        monkeypatch.setitem(FACTORS, key, item)
        item.validate_dependencies()
    leaves, outputs = expand_linear(end.definition, "score")
    assert list(leaves) == ["short", "long"] and list(outputs) == ["mid", "score"]
    frames = {
        s: pd.DataFrame(
            dict(date=pd.bdate_range("2025-01-02", periods=5).date, close=prices)
        )
        for s, prices in {"A": [4, 1, 1, 2, 3], "B": [1, 2, 2, 2, 3]}.items()
    }
    context = FactorContext("UTC", time(16))
    data = compute_factor("end", frames, context)
    first = data.loc[data.date == data.date.min()].sort_values("instrument_id")
    assert first.value.tolist() == [0.875, 0.625] and set(first.stage) == {"combined"}
    assert len(data) == 4
    prefix = compute_factor("end", {k: v.iloc[:4] for k, v in frames.items()}, context)
    pd.testing.assert_frame_equal(
        first.reset_index(drop=True),
        prefix.sort_values("instrument_id").reset_index(drop=True),
        check_exact=True,
    )


def test_invalid_dependency(monkeypatch):
    """缺失、同名、环、声明不一致及二次处理均应在读取行情前失败。"""
    monkeypatch.setitem(
        FACTORS, "mid", recipe("mid", dict(short=term(2), long=term(3)))
    )
    mid = dict(factor_id="mid", weight=0.5)
    for bad, match in [
        (recipe("end", dict(mid=mid, short=term(3))), "同名"),
        (recipe("end", dict(end=term(3), other=term(2))), "重名"),
        (recipe("end", dict(mid=mid, other=term(2)), warmup=2), "预热"),
        (recipe("end", dict(mid=mid, other=term(2)), unit="ratio"), "单位"),
        (recipe("end", dict(mid=mid, other=term(2)), frequency="1h"), "时点"),
        (
            recipe(
                "end",
                dict(
                    mid=dict(**mid, processing=dict(normalization="rank")),
                    other=term(2),
                ),
            ),
            "重复处理",
        ),
        (
            recipe(
                "end", dict(mid=dict(factor_id="absent", weight=0.5), other=term(2))
            ),
            "absent",
        ),
        (
            recipe("end", dict(mid=dict(factor_id="end", weight=0.5), other=term(2))),
            "end -> end",
        ),
    ]:
        with pytest.raises(ValueError, match=match):
            bad.validate_dependencies()


def test_volatility_window_parity():
    """逐窗计算与历史 Alpha 批量原值逐位一致，缺价只影响依赖它的窗口。"""
    pytest.importorskip("vnpy")
    from qrs.factor.evaluation.alphalens import alpha_series

    prices = pd.Series(
        [10.0, 11.0, 9.0, 10.0, 13.0, 13.0, 12.0, 14.0, None, 15.0, 14.0, 17.0, 12.0]
    )
    expected = pd.Series(
        [
            volatility_series(prices.iloc[max(i - 3, 0) : i + 1], 3).iloc[-1]
            for i in range(len(prices))
        ]
    )
    actual = alpha_series(
        prices, "rolling_volatility", dict(window=3, annualization_days=252)
    )
    pd.testing.assert_series_equal(actual, expected, check_exact=True)
