"""用手算、方言等价、低方差与未来变异检验统一二维表达式合同。"""

import numpy as np
import pandas as pd
import pytest

from qrs.factor.engine.expression import (
    ALPHA158_PRESETS,
    PanelNumpyBackend,
    canonical_expression_hash,
    evaluate_expression,
    expression_warmup,
)


@pytest.fixture
def panels():
    """提供带不同截面排序与曲率的完整日期网格。"""
    return {
        "close": pd.DataFrame(
            {"A": [1.0, 2.0, 4.0, 3.0, 6.0, 8.0], "B": [3.0, 1.0, 3.0, 5.0, 4.0, 7.0]},
            index=pd.date_range("2025-01-01", periods=6),
        )
    }


@pytest.mark.parametrize(
    "expr,dialect",
    [
        ("Delay(close,-1)", "qrs_expression"),
        ("Delta(close,-5)", "qrs_expression"),
        ("Ref($close,-1)", "qlib_expression"),
        ("Mean($close,0)", "alphagen_expression"),
        ("TsMean(close,True)", "qrs_expression"),
        ("unknown(close)", "qrs_expression"),
        ("close.shift(-1)", "qrs_expression"),
        ("__import__('os')", "qrs_expression"),
        ("close[0]", "qrs_expression"),
        ("Rank(close,2)", "qrs_expression"),
    ],
)
def test_rejects_unsafe_or_future_syntax(panels, expr, dialect):
    """所有方言在计算前拒绝非法偏移与非白名单节点。"""
    with pytest.raises(ValueError):
        evaluate_expression(expr, panels, dialect)


def test_dialects_compile_to_same_ast_and_nested_panel_math(panels):
    """方言映射保留相同数学身份，横截面与时序可以交替嵌套。"""
    qrs = "TsMean(CsRank(Delta(close,1)), 3)"
    alpha = "Mean(CSRank(Delta($close,1)), 3)"
    expected = panels["close"].diff().rank(axis=1, pct=True).rolling(3).mean()
    pd.testing.assert_frame_equal(evaluate_expression(qrs, panels), expected)
    pd.testing.assert_frame_equal(
        evaluate_expression(alpha, panels, "alphagen_expression"), expected
    )
    assert canonical_expression_hash(qrs) == canonical_expression_hash(
        alpha, "alphagen_expression"
    )
    assert expression_warmup(alpha, "alphagen_expression") == 3
    for expr, native in [
        ("Mean($close,3)/$close-1", "TsMean(close,3)/close-1"),
        ("Rank($close,3)", "TsRank(close,3)"),
    ]:
        pd.testing.assert_frame_equal(
            evaluate_expression(expr, panels, "qlib_expression"),
            evaluate_expression(native, panels),
        )
    future = {key: frame.copy() for key, frame in panels.items()}
    future["close"].iloc[4:] *= 100
    pd.testing.assert_frame_equal(
        evaluate_expression(alpha, future, "alphagen_expression").iloc[:4],
        expected.iloc[:4],
    )


def test_rolling_regression_extrema_and_weighted_operators(panels):
    """检验线性拟合、首个极值位置和线性加权的手算结果。"""
    linear = {"close": pd.DataFrame({"A": [1.0, 3.0, 5.0, 7.0]})}
    for name, expected in [
        ("TsSlope", 2.0),
        ("TsRsquare", 1.0),
        ("TsResi", 0.0),
        ("TsArgMax", 3.0),
        ("TsArgMin", 1.0),
        ("TsMad", 4 / 3),
        ("TsWma", 11 / 3),
    ]:
        assert evaluate_expression(f"{name}(close,3)", linear).iloc[
            2, 0
        ] == pytest.approx(expected)
    assert evaluate_expression("Greater(close, 2)", linear).iloc[0, 0] == 2
    assert evaluate_expression("Less(close, 2)", linear).iloc[-1, 0] == 2
    assert (
        evaluate_expression("IfElse(Sign(close-3), close, 9)", linear).iloc[1, 0] == 9
    )
    with pytest.raises(ValueError, match="缺少字段"):
        evaluate_expression("TsMean(vwap,3)", panels)


def test_correlations_remain_bounded_with_low_variance():
    """用显式中心化Pearson手算核对极低方差、正常与常数窗口。"""
    x = pd.DataFrame(
        {
            "low": 1 + np.arange(12) * 1e-12,
            "normal": np.arange(12, dtype=float),
            "constant": np.ones(12),
        }
    )
    y = x * 3 + 0.1
    data = {"x": x, "y": y}
    result = evaluate_expression(
        "Corr($x,$y,5)", data, "qlib_expression", backend=PanelNumpyBackend()
    )
    assert result.constant.isna().all()
    assert result[["low", "normal"]].dropna().abs().le(1).all().all()
    assert result.normal.iloc[-1] == pytest.approx(1)
    assert result.low.iloc[-1] == pytest.approx(
        np.corrcoef(x.low.iloc[-5:], y.low.iloc[-5:])[0, 1]
    )
    assert len(ALPHA158_PRESETS) == 20


@pytest.mark.parametrize(
    "name",
    [
        "Delay",
        "Delta",
        "TsMean",
        "TsStd",
        "TsMin",
        "TsMax",
        "TsSum",
        "TsRank",
        "Ewma",
        "TsSlope",
        "TsRsquare",
        "TsResi",
        "TsArgMax",
        "TsArgMin",
        "TsMad",
        "TsWma",
    ],
)
def test_all_time_operators_preserve_prefix(panels, name):
    """所有时序算子追加未来数据后都保持历史前缀。"""
    expr = f"{name}(close,3)"
    full = evaluate_expression(expr, panels)
    prefix = evaluate_expression(
        expr, {key: frame.iloc[:4] for key, frame in panels.items()}
    )
    pd.testing.assert_frame_equal(full.iloc[:4], prefix)


def test_batch_final_consumer_and_aliases(panels):
    """重复输入、输出别名和相同语法不同来源各自保留正确用途和离散摘要。"""
    from qrs.factor.engine import compile_formula
    from qrs.factor.engine.execution import evaluate_batch

    sign = compile_formula("Sign(close-1)", "qlib_alpha158")
    formulas = {
        "root": sign,
        "alias": sign,
        "double": compile_formula(
            "Abs(Sign(close-1))+Abs(Sign(close-1))", "qlib_alpha158"
        ),
        "other": compile_formula("Abs(Sign(close-1))+1", "factorminer"),
    }
    result = evaluate_batch(formulas, panels)
    for name, formula in formulas.items():
        one = evaluate_batch({name: formula}, panels)
        pd.testing.assert_frame_equal(one.values[name], result.values[name])
        pd.testing.assert_frame_equal(one.states[name], result.states[name])
    facts = result.diagnostics
    assert len(facts["discrete_node_hashes"]) == 2
    assert facts["peak_cached_nodes"] < facts["computed_nodes"] == 8
