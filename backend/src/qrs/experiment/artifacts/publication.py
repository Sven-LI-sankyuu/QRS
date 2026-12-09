"""将已验账标准包原子入库，保留来源、费用及引擎原始证据。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from math import isfinite, sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, cast

import pandas as pd

from qrs.analytics.performance import (
    anchor_equity_curve,
    annualized_return_percent,
    annualized_sharpe_ratio,
)
from qrs.config import Settings
from qrs.contracts import RunMode, StrictModel
from qrs.data.assets.contracts import (
    PlannedExternalDatasetRef,
)
from qrs.experiment.artifacts import validate_bundle
from qrs.experiment.artifacts.external_registration import (
    PLAN_LOCK,
    assert_external_run_owner,
    check_planned_external_result,
)
from qrs.experiment.definition.contracts import (
    ExperimentContract,
    PerformanceConfig,
    RunRecord,
    RunStatus,
)
from qrs.experiment.definition.index import Registry
from qrs.experiment.runs.service import _manifest
from qrs.io import (
    file_lock,
    read_json,
    read_yaml,
    sha256_file,
    write_json,
    write_yaml,
)
from qrs.storage.locking import exclusive_lock
from qrs.strategy.definition.registry import get_strategy, validate_parameters


def _number(value: object) -> Decimal:
    """读取有限金额或数量，避免二进制浮点累计误差。"""
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("回测金额或数量必须为有限数")
    return number


_EXTERNAL_LOCK = ".external-import.lock"

_EXTERNAL_CURRENT = "external-view"

_EXTERNAL_BASE = "external-initial"

_EXTERNAL_OBSERVATIONS = "external-observations"

_EXTERNAL_RECEIPT = "external-source.json"

_EXTERNAL_VIEWS = (
    "metrics.json",
    "manifest.json",
    "equity.parquet",
    "backtest-facts.json",
    "backtest-details.json",
    "closed-trades.parquet",
    "weights.parquet",
)


def _bind_external_plan(
    settings: Settings,
    contract: ExperimentContract,
    record: RunRecord,
    verified: Any,
    experiment_id: str | None,
) -> tuple[ExperimentContract, RunRecord]:
    """把实际解析的 Run 指向原登记，保留实际来源引用和计划合同各自的身份。"""
    if experiment_id is None:
        return contract, record
    planned = check_planned_external_result(settings, experiment_id, verified)
    if verified.meta["engine_id"] == "mt5":
        assert_external_run_owner(settings, experiment_id, record.run_id, planned=True)
    return planned, RunRecord.model_validate(
        {
            **record.model_dump(),
            "experiment_id": experiment_id,
            "resolved_config": {
                **record.resolved_config.model_dump(),
                "experiment_id": experiment_id,
            },
        }
    )


def _planned_receipt(contract: ExperimentContract) -> dict[str, str]:
    """区分历史补录与事前登记，后者返回原计划的内容摘要和登记时点。"""
    if isinstance(contract.data, PlannedExternalDatasetRef):
        return {
            "plan_sha256": contract.data.revision,
            "registered_at": contract.created_at.isoformat(),
            "registration_basis": "prospective_plan",
        }
    return {"registration_basis": "historical_import"}


class _PublicationRegistryTransaction(Registry):
    """让现有登记及其摘要查询复用一条短期 SQLite 事务连接。"""

    def __init__(self, settings: Settings, connection: sqlite3.Connection) -> None:
        """绑定当前连接，保留原 Registry 的所有写入及摘要实现。"""
        self.settings = settings
        self._transaction_connection = connection

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """借用外部事务，由调用者控制提交和回滚。"""
        yield self._transaction_connection


def _external_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """把标准表的日期和未知值转换为可归档 JSON，原精度保留在原表中。"""
    return cast(
        list[dict[str, Any]],
        json.loads(
            frame.to_json(orient="records", date_format="iso", double_precision=15)
        ),
    )


def _external_identity(meta: dict[str, Any]) -> tuple[str, str]:
    """同一引擎原生编号分配一份实验身份，内容冲突由证据摘要判断。"""
    identity = json.dumps(
        [meta["engine_id"], meta["native_run_id"]], separators=(",", ":")
    )
    digest = hashlib.sha256(identity.encode()).hexdigest()
    return f"exp-external-{digest}", f"run-external-{digest}"


class ExternalReplayRule(StrictModel):
    """在本机声明另一执行引擎如何复跑已登记的同一交易规则。"""

    strategy_id: str
    engine_id: str
    markets: list[str]
    frequencies: list[str]
    parameter_types: dict[str, Literal["int", "float", "bool", "str"]]
    fixed_parameters: dict[str, Any]


def _replay_parameters(settings: Settings, meta: dict[str, Any]) -> dict[str, Any]:
    """按已登记的第二引擎参数语义验证同规则对照，保持原生输入合同独立。"""
    path = settings.storage_root / "external_replays.json"
    rules = read_json(path)["replays"] if path.is_file() else []
    matches = [
        ExternalReplayRule.model_validate(row)
        for row in rules
        if row["strategy_id"] == meta["strategy_id"]
        and row["engine_id"] == meta["engine_id"]
    ]
    if len(matches) != 1:
        raise ValueError("此策略与外部对照引擎必须有唯一的本机执行登记")
    rule = matches[0]
    values = meta["parameters"]
    kinds = {"int": int, "float": float, "bool": bool, "str": str}
    if (
        meta["market"] not in rule.markets
        or meta["timeframe"] not in rule.frequencies
        or set(values) != set(rule.parameter_types)
        or not rule.fixed_parameters.keys() <= values.keys()
        or any(
            type(values[key]) is not kinds[kind]
            for key, kind in rule.parameter_types.items()
        )
        or any(
            json.dumps(values[key], sort_keys=True) != json.dumps(value, sort_keys=True)
            for key, value in rule.fixed_parameters.items()
        )
    ):
        raise ValueError("第二引擎的市场、频率、输入类型或固定交易规则与本机登记不符")
    return dict(values)


def _external_strategy_parameters(
    settings: Settings, meta: dict[str, Any]
) -> dict[str, Any]:
    """用同一策略兼容条件和参数合同核对登记与正式通用导入。"""
    strategy_id = meta["strategy_id"]
    definition, _, _ = get_strategy(strategy_id)
    if RunMode.BACKTEST not in definition.compatibility.modes:
        raise ValueError("通用外部包须使用已登记的回测策略及相应的执行引擎")
    if (
        meta["engine_id"] in {"vnpy", "qrs_parity", "mt5"}
        and meta["engine_id"] not in definition.backtest_engines
    ):
        raise ValueError("该策略未登记所选回测引擎")
    if "mt5" in definition.backtest_engines and meta["engine_id"] != "mt5":
        return _replay_parameters(settings, meta)
    if (
        meta["timeframe"] not in definition.compatibility.frequencies
        or meta["market"] not in definition.compatibility.markets
    ):
        raise ValueError("外部包的市场和周期须与已登记策略兼容")
    parameters = validate_parameters(strategy_id, meta["parameters"])
    if json.dumps(parameters, sort_keys=True) != json.dumps(
        meta["parameters"], sort_keys=True
    ):
        raise ValueError("外部包须提供全部由已登记模型解析的实际参数")
    return parameters


def _external_contract(
    settings: Settings, verified: Any
) -> tuple[ExperimentContract, RunRecord]:
    """以已登记策略和原件身份构造只供浏览的外部结果合同。"""
    from datetime import time, timedelta

    from qrs.data.assets.contracts import ExternalDatasetRef
    from qrs.experiment.definition.contracts import ResolvedRunConfig

    meta = verified.meta
    strategy_id = meta["strategy_id"]
    parameters = _external_strategy_parameters(settings, meta)
    definition, _, _ = get_strategy(strategy_id)
    start = datetime.fromisoformat(meta["requested_start"])
    end = datetime.fromisoformat(meta["requested_end"])
    end_day = end.date() + timedelta(days=end.time() != time())

    symbols = validate_bundle.symbols(meta)
    attribution = f"{meta['engine_id']} · {', '.join(symbols)} {meta['timeframe']}"
    description = (
        f"归档 {attribution} 的外部已执行账户记录。请求区间为 "
        f"{meta['requested_start']} 至 {meta['requested_end']}，实际覆盖为 "
        f"{meta['actual_start']} 至 {meta['actual_end']}。初始资金为 "
        f"{meta['initial_capital']} {meta['currency']}。"
        "费用条件与原始证据随 Run 工件保存。"
    )
    experiment_id, run_id = _external_identity(meta)
    imported = datetime.now(UTC)
    contract = ExperimentContract(
        experiment_id=experiment_id,
        schema_version="3.0",
        name=meta.get("name") or f"{definition.name} · {attribution}",
        hypothesis=meta.get("hypothesis")
        or f"核对 {attribution} 已提供的成交、区间和资金事实。",
        description=meta.get("description") or description,
        strategy_id=strategy_id,
        engine=meta["engine_id"],
        data=ExternalDatasetRef(
            source_id="external",
            engine_id=meta["engine_id"],
            dataset_id=meta.get("dataset_id")
            or f"{meta['engine_id']}:{','.join(symbols)}",
            revision=verified.core_digest,
            symbols=symbols,
            start=start.date(),
            end_exclusive=end_day,
            frequency=meta["timeframe"],
        ),
        mode=RunMode.BACKTEST,
        strategy_parameters=parameters,
        resolved_variants=[parameters],
        performance=PerformanceConfig.model_validate(meta["performance"])
        if meta.get("performance") is not None
        else None,
        created_at=imported,
        code_revision=f"external-model:sha256:{meta['model_sha256']}"
        if meta.get("model_sha256")
        else f"unavailable:external:{meta['engine_id']}",
        source_config=f"runs/{run_id}/external-bundle/bundle_meta.json",
    )
    record = RunRecord(
        run_id=run_id,
        experiment_id=experiment_id,
        strategy_id=strategy_id,
        status=RunStatus.COMPLETED,
        created_at=imported,
        finished_at=imported,
        resolved_config=ResolvedRunConfig(
            experiment_id=experiment_id,
            strategy_id=strategy_id,
            engine=meta["engine_id"],
            mode=RunMode.BACKTEST,
            code_revision=contract.code_revision,
            data=contract.data,
            strategy_parameters=parameters,
            performance=contract.performance,
        ),
    )
    return contract, record


def _external_daily_metrics(
    verified: Any, initial: Decimal
) -> tuple[dict[str, Any], pd.DataFrame | None]:
    """从已对账日终权益计算账户指标，只用确知的货币名义额表达换手。"""
    daily = verified.daily_equity
    if daily is None:
        return {}, None
    capital = float(initial)
    equity = daily["equity"].map(float)
    net = float(_number(daily["equity"].iloc[-1]) - initial)
    drawdown = (equity / equity.cummax().clip(lower=capital) - 1) * 100
    metrics = {
        "end_balance": float(equity.iloc[-1]),
        "total_net_pnl": net,
        "total_return": net / capital * 100,
        "max_ddpercent": float(drawdown.min()),
        "sample_days": len(daily),
        "start_date": daily["session_date"].iloc[0],
        "end_date": daily["session_date"].iloc[-1],
    }
    reference = verified.reference_prices
    if (
        reference is not None
        and len(reference) >= 2
        and reference["symbol"].nunique() == 1
    ):
        first, last = reference.iloc[0], reference.iloc[-1]
        benchmark = float((_number(last["close"]) / _number(first["close"]) - 1) * 100)
        metrics.update(
            benchmark_total_return_percent=benchmark,
            benchmark_price_basis="same_source_first_observed_close_to_last_close",
            benchmark_start_as_of=pd.Timestamp(first["as_of"]).isoformat(),
            benchmark_end_as_of=pd.Timestamp(last["as_of"]).isoformat(),
            excess_total_return_percent=(
                metrics["total_return"] - benchmark
                if pd.Timestamp(first["as_of"])
                == pd.Timestamp(verified.meta["actual_start"])
                else None
            ),
        )
    cost_model = verified.meta["cost_model"]
    if not equity.gt(0).all():
        return metrics, None
    frame = daily.rename(columns={"session_date": "date", "equity": "balance"}).copy()
    frame["ddpercent"] = drawdown
    frame["turnover"] = None
    notionals: dict[str, Decimal] = defaultdict(Decimal)
    if not verified.trades.empty:
        multiplier = cost_model.get("contract_size")
        if (
            multiplier is None
            or cost_model.get("notional_currency") != verified.meta["currency"]
        ):
            return metrics, frame
        size = _number(multiplier)
        if size <= 0:
            raise ValueError("账户换手的合约乘数必须为正数")
        for trade in verified.trades.itertuples(index=False):
            quantity = _number(trade.quantity)
            for session, price in (
                (trade.entry_session, trade.entry_price),
                (trade.exit_session, trade.exit_price),
            ):
                notionals[session] += quantity * _number(price) * size
    frame = daily.rename(columns={"session_date": "date", "equity": "balance"}).copy()
    frame["turnover"] = frame["date"].map(lambda session: float(notionals[session]))
    frame["ddpercent"] = drawdown
    ratios = frame["turnover"] / equity.shift(fill_value=capital)
    metrics["cumulative_turnover_ratio_percent"] = float(ratios.sum() * 100)
    metrics["average_daily_turnover_ratio_percent"] = float(ratios.mean() * 100)
    return metrics, frame


def _external_metrics(verified: Any) -> tuple[dict[str, Any], pd.DataFrame | None]:
    """分开保存已实现损益、已知交易成本与日终账户绩效。"""
    meta = verified.meta
    initial = _number(meta["initial_capital"])
    trades = verified.trades
    net_values = [_number(value) for value in trades["net_pnl"]]
    realized = sum(net_values, Decimal())
    metrics: dict[str, Any] = {
        "source": "external",
        "engine_id": meta["engine_id"],
        "native_run_id": meta["native_run_id"],
        "currency": meta["currency"],
        "curve_basis": "daily_equity"
        if verified.daily_equity is not None
        else "realized_balance",
        "evidence_tier": meta["evidence_tier"],
        "native_metrics": meta["native_metrics"],
        "capital": float(initial),
        "realized_net_pnl": float(realized),
        "realized_return_percent": float(realized / initial * 100),
        "completed_trade_count": len(trades),
        "win_rate": sum(value > 0 for value in net_values) / len(trades)
        if len(trades)
        else None,
        "start_date": meta["actual_start"][:10],
        "end_date": (pd.Timestamp(meta["actual_end"]) - pd.Timedelta(1, unit="ns"))
        .date()
        .isoformat(),
        "total_transaction_cost": None,
        "transaction_cost_ratio_percent": None,
        "cumulative_turnover_ratio_percent": None,
    }
    known_costs: dict[str, Decimal] = {}
    for key in ("commission", "slippage", "fees"):
        if trades[key].notna().all():
            value = sum((_number(v) for v in trades[key]), Decimal())
            known_costs[key] = value
            metrics[f"total_{key}"] = float(value)
    if len(known_costs) == 3:
        cost = sum(known_costs.values())
        metrics["total_transaction_cost"] = float(cost)
        metrics["transaction_cost_ratio_percent"] = float(cost / initial * 100)
    observed, equity = _external_daily_metrics(verified, initial)
    metrics.update(observed)
    return metrics, equity


def _external_annualized(
    verified: Any, metrics: dict[str, Any]
) -> list[dict[str, Any]]:
    """按冻结年化参数计算公用账户指标，并报告数学上无定义的项。"""
    daily = verified.daily_equity
    if daily is None:
        return []
    names = ("annual_return", "sharpe_ratio", "sortino_ratio", "calmar_ratio")
    metrics.update(dict.fromkeys(names))
    source = verified.meta.get("performance")
    if source is None:
        return [
            {
                "code": "annualization_unavailable",
                "metrics": list(names),
                "reason": "日终账已核对，源包未冻结年化观测数和无风险利率。",
            }
        ]
    config = PerformanceConfig.model_validate(source)
    periods = config.periods_per_year
    if periods is None:
        raise ValueError("外部账户绩效必须明确每年观测期数")
    risk_free = config.annual_risk_free_rate
    metrics.update(periods_per_year=periods, annual_risk_free_rate=risk_free)
    frame = daily.rename(columns={"session_date": "date", "equity": "balance"})
    if not frame["balance"].map(float).gt(0).all():
        return [
            {
                "code": "nonpositive_equity",
                "metrics": list(names),
                "reason": "观察包含非正权益，日对数收益没有定义。",
            }
        ]
    returns = anchor_equity_curve(frame, metrics["capital"])["return"]
    annual = annualized_return_percent(returns, periods)
    volatility = returns.std(ddof=1)
    downside = returns.loc[returns.lt(0)].std(ddof=0)
    max_drawdown = abs(metrics["max_ddpercent"])
    values = (
        annual,
        annualized_sharpe_ratio(returns, risk_free, periods)
        if len(returns) > 1 and volatility > 0
        else None,
        float(returns.mean() / downside * sqrt(periods)) if downside > 0 else None,
        annual / max_drawdown if max_drawdown > 0 else None,
    )
    for key, value in zip(names, values, strict=True):
        if value is not None and isfinite(value):
            metrics[key] = value
    ratio = metrics.get("average_daily_turnover_ratio_percent")
    if ratio is not None:
        metrics["annualized_turnover_ratio_percent"] = ratio * periods
    reasons = (
        "几何年化值超出可表示数值范围。",
        "日收益少于两期或样本波动为零。",
        "下跌日收益离散度为零或缺少下跌日。",
        "最大回撤为零或年化收益超出可表示数值范围。",
    )
    return [
        {"code": key + "_undefined", "metrics": [key], "reason": reason}
        for key, reason in zip(names, reasons, strict=True)
        if metrics[key] is None
    ]


def _external_realized_cash(verified: Any) -> dict[str, Any]:
    """按已对账的交易日累加实际入账，保留现金曲线的独立口径。"""
    initial = _number(verified.meta["initial_capital"])
    events: dict[str, Decimal] = defaultdict(Decimal)
    if verified.cash_events is not None:
        for event in verified.cash_events.itertuples(index=False):
            events[event.session_date] += _number(event.amount)
    else:
        for trade in verified.trades.itertuples(index=False):
            entering = _number(trade.entry_cash_pnl)
            events[trade.entry_session] += entering
            events[trade.exit_session] += _number(trade.net_pnl) - entering
    balance = peak = initial
    points = []
    for session, pnl in sorted(events.items()):
        balance += pnl
        peak = max(peak, balance)
        points.append(
            {
                "date": session,
                "balance": float(balance),
                "return_pct": float((balance / initial - 1) * 100),
                "drawdown_pct": float((balance / peak - 1) * 100),
            }
        )
    return {"basis": "realized_cash", "points": points}


def _external_receipt(verified: Any) -> dict[str, Any]:
    """冻结本次已验证包的内容身份、覆盖等级和缺口。"""
    return {
        "engine_id": verified.meta["engine_id"],
        "native_run_id": verified.meta["native_run_id"],
        "core_digest": verified.core_digest,
        "content_digest": verified.content_digest,
        "evidence_tier": verified.meta["evidence_tier"],
        "coverage_status": verified.meta["coverage_status"],
        "requested_start": verified.meta["requested_start"],
        "requested_end": verified.meta["requested_end"],
        "actual_start": verified.meta["actual_start"],
        "actual_end": verified.meta["actual_end"],
        "warnings": verified.warnings,
    }


def _external_write_view(
    folder: Path, run_id: str, bundle: Path, verified: Any
) -> None:
    """生成可完整切换的物理视图和标准工件清单。"""
    metrics, equity = _external_metrics(verified)
    receipt = _external_receipt(verified)
    receipt["warnings"] = [
        *receipt["warnings"],
        *_external_annualized(verified, metrics),
    ]
    if (
        "benchmark_price_basis" in metrics
        and metrics["excess_total_return_percent"] is None
    ):
        receipt["warnings"].append(
            {
                "code": "benchmark_initial_price_unobserved",
                "metrics": ["excess_total_return_percent"],
                "reason": (
                    "标的涨跌使用首个已观测日收盘至末收盘。"
                    "账户区间起点缺同源报价，超额收益留空。"
                ),
            }
        )
    if equity is None and verified.daily_equity is not None:
        receipt["warnings"] = [
            *receipt["warnings"],
            {
                "code": "notional_unavailable",
                "metrics": ["turnover", "platform_equity_chart"],
                "reason": "标准日终表已归档，原件未给出账户币种名义额换算。",
            },
        ]
    json.dumps(metrics, allow_nan=False)
    write_json(folder / "metrics.json", metrics)
    write_json(folder / "observations.json", receipt)
    files = [
        "run.yaml",
        "logs.txt",
        "metrics.json",
        "trade_outcomes.json",
        "realized_balance.json",
        "external-source.json",
        "external-view/observations.json",
    ]
    rows: dict[str, int | None] = {
        "trade_outcomes.json": len(verified.trades),
        "realized_balance.json": len(
            read_json(folder.parent / "realized_balance.json")["points"]
        ),
    }
    for name in (
        "run.yaml",
        "logs.txt",
        "trade_outcomes.json",
        "realized_balance.json",
        "external-source.json",
    ):
        (folder / name).symlink_to(Path("..") / name)
    (folder / "external-view").symlink_to(".")
    bundles = ["external-bundle"]
    (folder / "external-bundle").symlink_to("../external-bundle")
    if bundle != folder.parent / "external-bundle":
        shutil.copytree(bundle, folder / "observation-bundle")
        bundles.append("external-view/observation-bundle")
    for key in bundles:
        files.extend(
            str(path.relative_to(folder))
            for path in sorted((folder / key).rglob("*"))
            if path.is_file()
        )
    if equity is not None:
        equity.to_parquet(folder / "equity.parquet", index=False)
        files.append("equity.parquet")
        rows["equity.parquet"] = len(equity)
    for name in ("factors.parquet", "factor_metrics.json"):
        source = folder.parent / name
        if source.is_file():
            (folder / name).symlink_to(Path("..") / name)
            files.append(name)
            rows[name] = (
                len(pd.read_parquet(source)) if name.endswith(".parquet") else None
            )
    from qrs.experiment.artifacts.bundle_facts import write_bundle_facts

    files.extend(write_bundle_facts(folder, bundle, run_id, verified))
    if (bundle / "weights.parquet").is_file():
        weights = pd.read_parquet(bundle / "weights.parquet").rename(
            columns={
                "session_date": "datetime",
                "symbol": "vt_symbol",
                "weight": "target_weight",
            }
        )
        weights["sizing_basis"] = "current_equity"
        weights.to_parquet(folder / "weights.parquet", index=False)
        files.append("weights.parquet")
        rows["weights.parquet"] = len(weights)
    _manifest(folder, run_id, files, rows, mode=RunMode.BACKTEST)
    for name in (
        "run.yaml",
        "logs.txt",
        "trade_outcomes.json",
        "realized_balance.json",
        "external-source.json",
        "external-bundle",
        "external-view",
    ):
        (folder / name).unlink()


def _external_verify_view(run: Path, snapshot: Path | None = None) -> None:
    """在幂等读取和补录前，逐项核对本机已发布工件的哈希和范围。"""
    version = snapshot if snapshot is not None else run / _EXTERNAL_CURRENT
    manifest = read_json(version / "manifest.json")
    if manifest["run_id"] != run.name or manifest["mode"] != RunMode.BACKTEST.value:
        raise ValueError("外部回测的工件清单身份不符")
    for item in manifest["files"]:
        name = Path(item["path"])
        if name.parts[0] == _EXTERNAL_CURRENT:
            artifact = version.joinpath(*name.parts[1:])
        elif item["path"] in _EXTERNAL_VIEWS:
            artifact = version / name
        else:
            artifact = run / name
        if (
            not artifact.resolve().is_relative_to(run.resolve())
            or artifact.stat().st_size != item["bytes"]
            or sha256_file(artifact) != item["sha256"]
        ):
            raise ValueError(f"已冻结外部回测工件发生变化：{item['path']}")


def _external_write_core(
    run: Path, record: RunRecord, bundle: Path, verified: Any
) -> None:
    """写入不可变原始包、标准闭仓记录和独立的现金曲线。"""
    run.mkdir(parents=True)
    write_yaml(run / "run.yaml", record.model_dump(mode="json"))
    write_json(
        run / "trade_outcomes.json", {"items": _external_records(verified.trades)}
    )
    write_json(run / "realized_balance.json", _external_realized_cash(verified))
    write_json(run / _EXTERNAL_RECEIPT, _external_receipt(verified))
    (run / "logs.txt").write_text(
        "标准外部回测包已验账。原始证据、引擎、区间和缺口见外部来源工件。\n",
        encoding="utf-8",
    )
    from qrs.experiment.artifacts.forecast_artifacts import restore_forecast_artifacts

    restore_forecast_artifacts(run, bundle, verified)
    original = run / "external-bundle"
    shutil.copytree(bundle, original)
    view = run / _EXTERNAL_BASE
    view.mkdir()
    _external_write_view(view, record.run_id, original, verified)
    (run / _EXTERNAL_CURRENT).symlink_to(_EXTERNAL_BASE, target_is_directory=True)
    for name in _EXTERNAL_VIEWS:
        (run / name).symlink_to(Path(_EXTERNAL_CURRENT) / name)


def _publication_registry_paths(
    registry: Registry, contract: ExperimentContract, record: RunRecord
) -> tuple[Path | None, Path | None]:
    """检查正式索引归属，区分未登记的工件和存储冲突。"""
    try:
        experiment = registry.get_experiment_path(contract.experiment_id)
    except KeyError:
        experiment = None
    try:
        run = registry.get_run_path(record.run_id)
    except KeyError:
        run = None
    return experiment, run


def _register_published_run(
    registry: Registry,
    destination: Path,
    contract: ExperimentContract,
    record: RunRecord,
    *,
    refresh_existing: bool = False,
) -> None:
    """在一次事务内写入完整实验、运行索引和查询摘要。"""
    run = destination / "runs" / record.run_id
    write_factors = False
    try:
        with registry._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            index = _PublicationRegistryTransaction(registry.settings, connection)
            experiment_path, run_path = _publication_registry_paths(
                index, contract, record
            )
            if (
                (experiment_path is not None and experiment_path != destination)
                or (run_path is not None and run_path != run)
                or (run_path is not None and experiment_path is None)
            ):
                raise ValueError("外部回测的 Registry 归属不符")
            if run_path is not None:
                if index.get_run_record(record.run_id) != record:
                    raise ValueError("外部回测 Registry Run 与冻结工件不符")
                if refresh_existing:
                    index.refresh_experiment_summary(contract.experiment_id)
                return
            if experiment_path is None:
                write_factors = True
                index.register_experiment(contract, destination)
            index.register_run(record, run, metrics=read_json(run / "metrics.json"))
            factor_rows = index._factor_instance_rows(contract)
            if factor_rows:
                write_factors = True
                connection.executemany(
                    "INSERT OR REPLACE INTO factor_instances("
                    "experiment_id, factor_key, factor_id, parameters_json, "
                    "processing_json) VALUES (?,?,?,?,?)",
                    factor_rows,
                )
                index._write_factor_indexes()
    except Exception:
        if write_factors:
            registry._write_factor_indexes()
        raise


def _publish_external_stage(
    registry: Registry,
    destination: Path,
    contract: ExperimentContract,
    record: RunRecord,
    staging: Path,
    staged_run: Path,
) -> None:
    """新实验发布整目录，事前实验只发布已核验 Run；索引失败原子撤回目录。"""
    if isinstance(contract.data, PlannedExternalDatasetRef):
        source = staged_run
        target = destination / "runs" / record.run_id
    else:
        source = staging
        target = destination
    source.rename(target)
    try:
        _register_published_run(registry, destination, contract, record)
    except Exception:
        target.rename(source)
        raise


def _external_refresh(
    registry: Registry, run: Path, record: RunRecord, metrics: dict[str, Any]
) -> None:
    """把一份完整观察视图和实验摘要在同一事务中更新。"""
    with registry._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        index = _PublicationRegistryTransaction(registry.settings, connection)
        index.finish_run(record, run, metrics)


def _external_return(run: Path) -> dict[str, Any]:
    """从当前完整投影生成回执，不把原文原件路径暴露到命令结果。"""
    from qrs.experiment.artifacts.external_bundle import publication_paths

    record = read_yaml(run / "run.yaml")
    selected = run / (run / _EXTERNAL_CURRENT).readlink()
    view = read_json(selected / "observations.json")
    metrics = read_json(selected / "metrics.json")
    return {
        **view,
        **publication_paths(record["strategy_id"], record["experiment_id"]),
        "experiment_id": record["experiment_id"],
        "run_id": record["run_id"],
        "curve_basis": metrics["curve_basis"],
        "sample_days": metrics.get("sample_days", 0),
        "metrics": metrics,
    }


def _external_assert_same_core(run: Path, verified: Any) -> None:
    """确认补录或重试只对应已经冻结的同一外部原生运行。"""
    saved = read_json(run / _EXTERNAL_RECEIPT)
    incoming = _external_receipt(verified)
    if any(
        saved[key] != incoming[key]
        for key in ("engine_id", "native_run_id", "core_digest")
    ):
        raise ValueError("同一外部原生编号已登记不同核心证据")
    _external_verify_view(run)


def _external_assert_same_tables(run: Path, verified: Any) -> None:
    """补录不得改写已经归档的同名标准观察表。"""
    prior = read_json(run / "external-bundle" / "bundle_meta.json")
    old = {
        record["path"]: record
        for field in ("table_files", "raw_files")
        for record in prior[field]
    }
    new = {
        record["path"]: record
        for field in ("table_files", "raw_files")
        for record in verified.meta[field]
    }
    if any(old[key] != new[key] for key in old.keys() & new.keys()):
        raise ValueError("补录包含已经归档的标准表，但字节内容发生变化")


def _external_update_view(
    registry: Registry, run: Path, record: RunRecord, bundle: Path, verified: Any
) -> dict[str, Any]:
    """只对原 Run 追加完整证据，用单次路径替换切换全部查询工件。"""
    previous = _external_return(run)
    current = run / _EXTERNAL_CURRENT
    if previous["evidence_tier"] == "reconciled_daily_equity":
        if previous["content_digest"] != verified.content_digest:
            raise ValueError("此 Run 已有不同的完整观察证据")
        indexed = next(
            row
            for row in registry.list_runs(record.experiment_id)
            if row["run_id"] == record.run_id
        )
        if indexed["metrics"] != previous["metrics"]:
            _external_refresh(registry, run, record, previous["metrics"])
        return previous
    _external_assert_same_tables(run, verified)
    destination = run / _EXTERNAL_OBSERVATIONS
    if destination.exists():
        archived = read_json(destination / "observations.json")
        if archived["content_digest"] != verified.content_digest:
            raise ValueError("已暂存另一份完整观察证据")
    else:
        with TemporaryDirectory(dir=run, prefix=".external-observations-") as temp:
            staged = Path(temp)
            _external_write_view(staged, record.run_id, bundle, verified)
            staged.rename(destination)
    _external_verify_view(run, destination)
    old_view = current.readlink()
    temporary = run / ".external-view.next"
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(_EXTERNAL_OBSERVATIONS, target_is_directory=True)
    temporary.replace(current)
    try:
        _external_refresh(registry, run, record, read_json(run / "metrics.json"))
    except Exception:
        temporary.symlink_to(old_view, target_is_directory=True)
        temporary.replace(current)
        raise
    _external_verify_view(run)
    return _external_return(run)


def publish_external_bundle(
    settings: Settings,
    registry: Registry,
    bundle_dir: Path,
    verified: Any,
    *,
    experiment_id: str | None = None,
) -> dict[str, Any]:
    """发布已验证标准包，按相同原生身份幂等接受完全相同的证据。"""
    contract, record = _external_contract(settings, verified)
    root = settings.experiments_root
    with (
        file_lock(registry.run_lock_path, shared=True),
        exclusive_lock(root / _EXTERNAL_LOCK, wait=True),
        exclusive_lock(root / PLAN_LOCK, wait=True) if experiment_id else nullcontext(),
    ):
        contract, record = _bind_external_plan(
            settings, contract, record, verified, experiment_id
        )
        destination = root / contract.experiment_id
        run = destination / "runs" / record.run_id
        planned_receipt = _planned_receipt(contract)
        if not experiment_id and not run.exists():
            assert_external_run_owner(settings, contract.experiment_id, record.run_id)
        if run.exists() or (not experiment_id and destination.exists()):
            saved = ExperimentContract.model_validate(
                read_yaml(destination / "experiment.yaml")
            )
            if saved.model_dump(exclude={"created_at"}) != contract.model_dump(
                exclude={"created_at"}
            ):
                raise ValueError("同一外部回测已有不同的冻结实验合同")
            _external_assert_same_core(run, verified)
            saved_run = RunRecord.model_validate(read_yaml(run / "run.yaml"))
            _register_published_run(registry, destination, saved, saved_run)
            if verified.daily_equity is not None:
                return {
                    **_external_update_view(
                        registry, run, saved_run, bundle_dir, verified
                    ),
                    **planned_receipt,
                }
            original = read_json(run / _EXTERNAL_RECEIPT)
            if (
                original["evidence_tier"] == "trades_only"
                and original["content_digest"] != verified.content_digest
            ):
                raise ValueError("同一外部回测已归档不同的交易证据包")
            return {**_external_return(run), **planned_receipt}
        with TemporaryDirectory(dir=root, prefix=".external-import-") as temporary:
            staging = Path(temporary) / "experiment"
            staged_run = staging / "runs" / record.run_id
            _external_write_core(staged_run, record, bundle_dir, verified)
            write_yaml(staging / "experiment.yaml", contract.model_dump(mode="json"))
            _external_verify_view(staged_run)
            _publish_external_stage(
                registry, destination, contract, record, staging, staged_run
            )
    return {**_external_return(run), **planned_receipt}


def attach_bundle_observations(
    settings: Settings, registry: Registry, run_id: str, bundle_dir: Path, verified: Any
) -> dict[str, Any]:
    """为同一已发布回测 Run 原位补录，保持核心成交和配置不可变。"""
    if verified.daily_equity is None:
        raise ValueError("补录必须提供已经核对的完整日终权益")
    contract, candidate = _external_contract(settings, verified)
    if candidate.run_id != run_id:
        raise ValueError("所给 Run ID 与外部原件的引擎和原生编号不符")
    root = settings.experiments_root
    with (
        file_lock(registry.run_lock_path, shared=True),
        exclusive_lock(root / _EXTERNAL_LOCK, wait=True),
    ):
        expected = root / contract.experiment_id / "runs" / run_id
        run = registry.get_run_path(run_id)
        if run != expected:
            raise ValueError("外部补录的 Run 存储归属不符")
        _external_assert_same_core(run, verified)
        record = RunRecord.model_validate(read_yaml(run / "run.yaml"))
        if (
            record.status is not RunStatus.COMPLETED
            or record.resolved_config != candidate.resolved_config
        ):
            raise ValueError("外部补录的运行配置或终态不符")
        return _external_update_view(registry, run, record, bundle_dir, verified)
