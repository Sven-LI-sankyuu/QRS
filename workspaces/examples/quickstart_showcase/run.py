"""一次初始化隔离工作区，共享合成日线并依次验证研究、回测和有限模拟。"""

import argparse
import json
import os
import shutil
import signal
from pathlib import Path
from time import perf_counter

import exchange_calendars as xcals
import numpy as np
import pandas as pd
from paper import simulate
from verify import backtests, factors

from qrs.config import get_settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import DataFeedDefinition
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import register_experiment
from qrs.experiment.runs.service import execute_experiment
from qrs.io import read_json, write_json, write_yaml
from qrs.optional_dependencies import require_optional
from qrs.strategy.implementations.multi_factor_rank import MultiFactorRankStrategy
from qrs.workspace import initialize_workspace, register

CHANNEL = dict(entry_window=20, exit_window=10, price_add=2.0)
CAPITAL = 100_000
EXPOSURE = 0.6
RANK = dict(
    momentum_window=20,
    trend_window=30,
    volatility_window=20,
    allocation="inverse_volatility",
    rebalance_interval=10,
    price_add=3.0,
)
SYMBOLS = [f"SYN{i:02d}" for i in range(1, 15)]


def prepare(root):
    """初始化标准目录，登记示例源码，按交易所实际收盘时间发布单一版本。"""
    initialize_workspace(root, with_examples=True)
    settings = get_settings()
    if (
        settings.workspace_root != root
        or settings.storage_root != root / "storage"
        or settings.runtime_root != root / ".runtime"
    ):
        raise ValueError("工作区与结果路径不一致")
    source = Path(__file__).resolve().parents[1] / "factor_to_deployment/strategy.py"
    shutil.copyfile(source, root / "strategies/rank.py")
    descriptor = read_json(root / "qrs-workspace.json")
    shutil.copyfile(Path(__file__).with_name("trend.py"), root / "factors/trend.py")
    descriptor["entries"]["factor"]["moving_average_distance"] = dict(
        source="factors/trend.py"
    )
    descriptor["entries"]["strategy"]["example_factor_rank"] = dict(
        source="strategies/rank.py"
    )
    write_json(root / "qrs-workspace.json", descriptor)
    register(settings, "factor", "example_momentum")
    register(settings, "factor", "moving_average_distance")
    for name in ("example_channel", "example_factor_rank"):
        register(settings, "strategy", name)
    definition = DataFeedDefinition(
        feed_id="synthetic.us_equity.1d.adj",
        name="合成美股日线（无公司行动）",
        provider="synthetic",
        topic="us_equity",
        data_kind="equity_bars",
        frequency="1d",
        price_adjustment="total_return",
        time_basis="session_close",
    )
    write_json(
        settings.config_root / f"data/feeds/{definition.feed_id}.json",
        definition.model_dump(mode="json"),
    )
    calendar = xcals.get_calendar("XNYS", start="2023-10-01", end="2025-03-01")
    days = calendar.sessions_in_range("2023-11-01", "2025-02-14")
    times = [calendar.session_close(day) for day in days]
    t = np.arange(len(days)) - days.searchsorted("2024-01-01")
    rng = np.random.default_rng(20261215)
    frames = []
    for i, symbol in enumerate(SYMBOLS):
        close = np.round(
            65
            + 2 * i
            + t * 0.012
            - (6 + i / 4) * np.cos(t * 2 * np.pi / (42 + i) + i)
            + rng.normal(0, 0.38 + i / 15, len(days)),
            2,
        )
        opening = np.round(
            np.r_[close[0], close[:-1]] + rng.normal(0, 0.16, len(days)), 2
        )
        frame = pd.DataFrame(
            dict(
                symbol=symbol,
                timestamp=times,
                available_at=times,
                open=opening,
                high=np.round(np.maximum(opening, close) + 0.26, 2),
                low=np.round(np.minimum(opening, close) - 0.26, 2),
                close=close,
                adjclose=close,
                volume=rng.integers(100000, 500000, len(days)).astype(float),
                dividends=0.0,
                split_numerator=1.0,
                split_denominator=1.0,
            )
        )
        for key in ("open", "high", "low", "close"):
            frame["raw_" + key] = frame[key]
        frames.append(frame)
    saved = merge_feed(
        settings,
        definition.feed_id,
        pd.concat(frames, ignore_index=True),
        definition.contract(),
        eligibility="research",
    )
    return dict(
        feed_id=definition.feed_id,
        revision=saved["revision"],
        symbols=SYMBOLS,
        start="2024-01-01",
        end_exclusive="2025-01-01",
        availability_policy="session_close",
        survivorship_bias="fixed_scope",
    )


def study():
    """按同一输出与三个标签分别检验五组收益、双边换手和交易成本。"""
    spec = MultiFactorRankStrategy.factor_research_parameters(
        {**RANK, "include_trend": False}, 14
    )
    spec["factors"][0]["factor_id"] = "example_momentum"
    labels = [dict(label_key=f"forward_{n}", horizon=n) for n in (1, 5, 20)]
    spec["evaluation"]["labels"] = labels
    for analysis in spec["evaluation"]["analyses"]:
        analysis.update(
            label_keys=[x["label_key"] for x in labels],
            quantiles=5,
            min_assets=10,
            commission_bps=5,
            slippage_bps=5,
        )
    return dict(
        name="首秀因子 · 动量与低波动对照",
        mode="research",
        factor_research=spec,
        hypothesis="比较动量与低波动的截面排序、换手和费用影响。",
    )


def backtest(name, exposure, *, rotation=False):
    """单资产仅改变目标敞口，轮动按动量、趋势与低波动综合排名筛选。"""
    return dict(
        name=name,
        mode="backtest",
        engine="vnpy",
        strategy_id="example_factor_rank" if rotation else "example_channel",
        strategy_parameters=RANK if rotation else CHANNEL,
        hypothesis="按动量、均线偏离与低波动综合排名筛选，按波动率倒数分配资金。"
        if rotation
        else "收盘突破此前二十日高点入场，跌破此前十日低点退出。",
        portfolio=dict(capital=CAPITAL, gross_exposure=exposure),
        cost=dict(commission_rate=0, slippage=0),
        execution=dict(contract_size=1, price_tick=0.01),
    )


def execute(root, registry, key, data, config):
    """经正式登记与执行服务生成冻结结果，保留失败运行编号。"""
    path = root / f"experiments/{key}.yaml"
    write_yaml(
        path,
        dict(
            **config,
            data=data,
            description="固定种子的合成行情，未计回测费用与滑点。仅供检查研究流程。",
        ),
    )
    settings = get_settings()
    contract = register_experiment(
        settings,
        registry,
        path,
        group="quickstart-compare" if key in ("base", "half") else None,
        tags=["guide-example"] if key in ("base", "study") else [],
    )
    (run,) = execute_experiment(settings, registry, contract.experiment_id)
    if run.status.value != "completed":
        raise RuntimeError(f"{run.run_id} {run.error}")
    return dict(
        experiment=contract.experiment_id,
        run=run.run_id,
        url="/experiments/" + contract.experiment_id,
    )


def showcase(root):
    """记录阶段计时、原始错误及网页身份，最后核对查询可见性。"""
    from qrs.api.queries import QueryService

    start = perf_counter()
    result = {"seconds": {}}
    stage = "prepare"

    def finish():
        """完成一段后立即写出回执，便于中途失败查证。"""
        nonlocal start
        result["seconds"][stage] = round(perf_counter() - start, 3)
        write_json(root / "result.json", result)
        print(stage, result["seconds"][stage], flush=True)
        start = perf_counter()

    try:
        data = prepare(root)
        result["data"] = data
        registry = Registry(get_settings())
        finish()
        single = {**data, "symbols": SYMBOLS[:1]}
        for stage, scope, config in [
            (
                "portfolio",
                data,
                backtest("首秀组合 · 趋势过滤与波动率缩放", 0.45, rotation=True),
            ),
            ("study", data, study()),
            (
                "half",
                single,
                backtest("首秀对照 · 20/10 通道突破（稳健半仓版）", EXPOSURE / 2),
            ),
            ("base", single, backtest("首秀对照 · 20/10 通道突破（基准版）", EXPOSURE)),
        ]:
            result[stage] = execute(root, registry, stage, scope, config)
            finish()
        stage = "comparison"
        query = QueryService(get_settings(), registry)
        comparison = query.result_comparison(
            [result[k]["experiment"] for k in ("base", "half")]
        )
        result[stage] = {k: comparison[k] for k in ("comparable", "differences")}
        if comparison["comparable"] or set(comparison["differences"]) != {
            "组合资金或总敞口不同",
            "策略参数不同，作为明确比较变量展示",
        }:
            raise ValueError(result[stage])
        print(result[stage], flush=True)
        finish()
        stage = "verification"
        result[stage] = dict(
            backtests=backtests(registry, result),
            factors=factors(query, result["study"]["run"]),
        )
        finish()
        stage = "paper"
        result[stage] = simulate(
            root,
            result["base"],
            single,
            dict(**CHANNEL, capital=CAPITAL, gross_exposure=EXPOSURE),
        )
        finish()
        stage = "overview"
        summary = query.overview()
        rows = (
            summary["recent_backtest_experiments"]
            + summary["recent_factor_experiments"]
        )
        if (
            summary["errors"]
            or summary["experiment_count"] != 4
            or summary["counts"]["completed_backtests"] != 3
            or summary["counts"]["active_paper"] != 0
            or [d["deployment_id"] for d in summary["deployments"]]
            != [result["paper"]["deployment"]]
            or summary["alerts"]
            or not all(r["trend"] for r in rows)
            or {r["experiment_id"] for r in rows if r["guide_example"]}
            != {result[k]["experiment"] for k in ("base", "study")}
        ):
            raise ValueError(
                f"概览异常 {summary['errors']} {summary['counts']} {summary['alerts']}"
            )
        result[stage] = summary["deployments"]
        finish()
    except BaseException as error:
        if (
            not isinstance(error, FileExistsError)
            and (root / "qrs-workspace.json").exists()
        ):
            result["failed"] = dict(stage=stage, error=repr(error))
            write_json(root / "result.json", result)
        raise
    print(json.dumps(result, ensure_ascii=False, indent=2))


def interrupt(signum, frame):
    """使终止信号经过模拟退出处理。"""
    raise KeyboardInterrupt(f"收到信号 {signum}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    root = parser.parse_args().workspace.resolve()
    require_optional(
        "vnpy,research", "vnpy", "vnpy_portfoliostrategy", "polars", "alphalens"
    )
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise FileExistsError("首秀要求新的空目录")
    os.environ.update(
        QRS_WORKSPACE=str(root),
        QRS_STORAGE_ROOT=str(root / "storage"),
        QRS_RUNTIME_ROOT=str(root / ".runtime"),
    )
    signal.signal(signal.SIGTERM, interrupt)
    showcase(root)
