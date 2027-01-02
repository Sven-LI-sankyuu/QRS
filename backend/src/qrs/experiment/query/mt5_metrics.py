"""MT5 报告值和明确选中的事后日终复算，仅进入可重建的查询投影。"""

from hashlib import sha256
from pathlib import Path

from qrs.experiment.definition.contracts import PerformanceConfig
from qrs.io import read_json


def posthoc_policy(settings):
    """只有明确列出的运行参与复算。新实验、同策略的新运行均不继承。"""
    path = settings.config_root / "experiments" / "mt5-posthoc.json"
    if not path.exists():
        return {}, "mt5-1"
    raw = read_json(path)
    ids = raw.pop("run_ids", None)
    if (
        not isinstance(ids, list)
        or not all(isinstance(r, str) and r.strip() for r in ids)
        or len(set(ids)) != len(ids)
        or set(raw) != {"periods_per_year", "annual_risk_free_rate"}
        or type(raw["periods_per_year"]) is not int
        or type(raw["annual_risk_free_rate"]) not in (int, float)
    ):
        raise ValueError("MT5 事后复算需列出不重复的运行编号、年化期数和无风险利率")
    config = PerformanceConfig.model_validate(raw)
    digest = sha256(config.model_dump_json().encode())
    for run_id in sorted(ids):
        digest.update(b"\0" + run_id.encode())
    return dict.fromkeys(ids, config), "mt5-1-" + digest.hexdigest()


def mt5_metrics(metrics, root: Path, run_id, policy):
    """逐笔成交报告与账户日账分别取值，任何原生指标都不替代 QRS 指标。"""
    native = metrics.get("native_metrics") or {}
    result = {
        "native_sharpe_ratio": native.get("sharpe_ratio"),
        "native_max_ddpercent": native.get("max_drawdown_percent"),
        "total_days": metrics.get("sample_days"),
        "posthoc": None,
    }
    config = policy.get(run_id)
    if (
        config is None
        or metrics.get("periods_per_year") is not None
        or metrics.get("evidence_tier") != "reconciled_daily_equity"
    ):
        return result
    import pandas as pd

    from qrs.experiment.artifacts.publication import daily_performance
    from qrs.experiment.query.market_review import verified_artifact
    from qrs.experiment.query.models import PosthocPerformance

    path = verified_artifact(
        root, run_id, "external-view/observation-bundle/daily_equity.parquet"
    )
    if path is None:
        path = verified_artifact(root, run_id, "external-bundle/daily_equity.parquet")
    if path is None:
        raise ValueError("事后复算缺少已核验日账")
    daily = pd.read_parquet(path, columns=["session_date", "equity"])
    if (
        len(daily) != metrics["sample_days"]
        or daily.empty
        or float(daily.equity.iloc[-1]) != metrics["end_balance"]
    ):
        raise ValueError("事后复算日账与运行摘要不一致")
    values = {k: metrics[k] for k in ("capital", "max_ddpercent")}
    issues = daily_performance(daily, values, config)
    undefined = {k: entry["code"] for entry in issues for k in entry["metrics"]}
    if len(daily) < 2:
        for name in ("annual_return", "sharpe_ratio", "sortino_ratio", "calmar_ratio"):
            values[name] = None
            undefined[name] = "insufficient_observations"
    result["posthoc"] = PosthocPerformance(
        **{k: v for k, v in values.items() if k in PosthocPerformance.model_fields},
        undefined=undefined,
    ).model_dump()
    return result
