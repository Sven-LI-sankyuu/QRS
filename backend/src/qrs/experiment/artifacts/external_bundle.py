"""连接可独立分发的标准包工具和平台发布器。

验证操作只读。发布和补录先冻结输入目录，再用同一份字节完成原件复算与登记。
MT5 保留既有编号和查询工件；其余引擎由通用发布器保存。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Protocol, cast
from urllib.parse import quote

import pandas as pd

from qrs.config import Settings
from qrs.experiment.artifacts import validate_bundle
from qrs.experiment.backtest.engines.mt5 import to_bundle as mt5_bundle
from qrs.experiment.definition.index import Registry
from qrs.strategy.definition.registry import validate_parameters


class VerifiedExternalBundle(Protocol):
    """声明平台消费的验账结果；独立工具提供对应数据类。"""

    meta: dict[str, Any]
    trades: pd.DataFrame
    daily_equity: pd.DataFrame | None
    daily_positions: pd.DataFrame | None
    reference_prices: pd.DataFrame | None
    cash_events: pd.DataFrame | None
    content_digest: str
    core_digest: str
    warnings: list[dict[str, Any]]


@contextmanager
def _snapshot(source: Path) -> Iterator[Path]:
    """复制 v1 的两层目录；拒绝链接与特殊文件，发布只读这一份私有副本。"""
    if source.is_symlink() or not source.is_dir():
        raise ValueError("外部回测包必须是普通目录")
    with TemporaryDirectory(prefix="external-backtest-") as temporary:
        root = Path(temporary) / "bundle"
        root.mkdir()
        for current, directories, files, fd in os.fwalk(source, follow_symlinks=False):
            relative = Path(current).relative_to(source)
            if directories and (relative != Path(".") or directories != ["raw"]):
                raise ValueError("标准包只允许 raw 子目录")
            for name in directories:
                if not stat.S_ISDIR(
                    os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                ):
                    raise ValueError("标准包不接受链接目录")
                (root / relative / name).mkdir()
            for name in files:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as original:
                    if not stat.S_ISREG(os.fstat(original.fileno()).st_mode):
                        raise ValueError("标准包只接受普通文件")
                    with (root / relative / name).open("xb") as target:
                        shutil.copyfileobj(original, target)
        yield root


def _raw(bundle: Path, meta: dict[str, Any]) -> dict[str, Path]:
    """把经过校验的原件角色映射到同一快照中的文件。"""
    return {entry["role"]: bundle / entry["path"] for entry in meta["raw_files"]}


def verify_external_bundle(bundle_dir: Path) -> VerifiedExternalBundle:
    """只读校验金额、交易身份、时间、覆盖和证据；不初始化平台存储。"""
    return cast(
        VerifiedExternalBundle,
        validate_bundle.verify_external_bundle(Path(bundle_dir)),
    )


def _research_text(meta: dict[str, Any]) -> tuple[str, str]:
    """保留来源方的研究说明，缺省时明确说明只复核已执行结果。"""
    symbols = ", ".join(validate_bundle.symbols(meta))
    return (
        meta.get("hypothesis") or "复核外部测试器报告与成交记录是否一致。",
        meta.get("description")
        or f"核对 {symbols} {meta['timeframe']} 的实际成交和账户。",
    )


def _verify_mt5_source(
    bundle: Path, verified: VerifiedExternalBundle, registration: Path
) -> dict[str, Path]:
    """由登记参数与原件重建标准表，阻止重签摘要后篡改价格、盈亏或原生指标。"""
    meta = verified.meta
    performance = meta.get("performance")
    if performance is not None and performance != {
        "periods_per_year": 240,
        "annual_risk_free_rate": 0,
    }:
        raise ValueError(
            "MT5 历史日终查询固定每年 240 期和零无风险利率，标准包与此口径不符"
        )
    raw = _raw(bundle, meta)
    core_roles = {"mt5_report", "mt5_deals", "mt5_submission"}
    observed_roles = {
        "mt5_account",
        "mt5_bars",
        "mt5_replay_report",
        "mt5_replay_deals",
    }
    for entry in meta["raw_files"]:
        role = entry["role"]
        if role not in core_roles | observed_roles or (entry["scope"] == "core") != (
            role in core_roles
        ):
            raise ValueError("MT5 原件角色或对应的证据范围不符")
    if not {"mt5_report", "mt5_deals"} <= raw.keys() or len(raw) != len(
        meta["raw_files"]
    ):
        raise ValueError("MT5 缺少报告、成交原件，或原件角色重复")
    if ("mt5_replay_report" in raw) != ("mt5_replay_deals" in raw):
        raise ValueError("MT5 重跑报告和成交须成对提供")
    if (
        meta["evidence_tier"] == "reconciled_daily_equity"
        and not {"mt5_account", "mt5_bars"} <= raw.keys()
    ):
        raise ValueError("MT5 日终证据须提供同源账户和报价原件")
    identity = {
        key: meta[key]
        for key in (
            "strategy_id",
            "market",
            "symbol",
            "timeframe",
            "currency",
            "currency_decimals",
            "requested_start",
            "requested_end",
            "actual_start",
            "actual_end",
            "coverage_status",
            "termination_reason",
            "model_sha256",
            "expected_sessions",
            "hypothesis",
            "description",
        )
        if key in meta
    }
    identity["commission_per_lot"] = meta["cost_model"]["commission_per_lot"]
    with TemporaryDirectory(prefix="mt5-rebuild-") as temporary:
        replica = Path(temporary) / "bundle"
        mt5_bundle.convert_mt5_to_bundle(
            raw["mt5_report"],
            raw["mt5_deals"],
            identity,
            replica,
            registration_path=registration,
            submission_path=raw.get("mt5_submission"),
            account_path=raw.get("mt5_account"),
            bars_path=raw.get("mt5_bars"),
            replay_report_path=raw.get("mt5_replay_report"),
            replay_deals_path=raw.get("mt5_replay_deals"),
        )
        rebuilt = verify_external_bundle(replica)
        for key in (
            "parameters",
            "native_metrics",
            "cost_model",
            "native_run_id",
            "initial_capital",
            "timeframe",
            "symbol",
            "currency",
            "evidence_tier",
            "expected_sessions",
        ):
            if meta.get(key) != rebuilt.meta.get(key):
                raise ValueError(f"MT5 原件与标准元数据不符 ({key})")
        for name in (
            "trades",
            "daily_equity",
            "daily_positions",
            "reference_prices",
            "cash_events",
        ):
            original_table, rebuilt_table = (
                getattr(verified, name),
                getattr(rebuilt, name),
            )
            if original_table is None and rebuilt_table is None:
                continue
            try:
                pd.testing.assert_frame_equal(
                    original_table, rebuilt_table, check_like=True, check_exact=True
                )
            except AssertionError as error:
                raise ValueError(f"MT5 原件与标准表不符 ({name})") from error
    return raw


def _parameters(verified: VerifiedExternalBundle) -> None:
    """用本地独立策略登记验证提交值及类型；拒绝模型隐式转换后的差异。"""
    meta = verified.meta
    if meta["engine_id"] != "mt5":
        return  # 通用发布、校验和补录均由其实际执行器的合同校验输入。
    expected = validate_parameters(meta["strategy_id"], meta["parameters"])
    if json.dumps(expected, sort_keys=True) != json.dumps(
        meta["parameters"], sort_keys=True
    ):
        raise ValueError("标准包参数与已登记的参数模型不符")


def import_external_bundle(
    settings: Settings,
    registry: Registry,
    bundle_dir: Path,
    *,
    allow_trades_only: bool = False,
    experiment_id: str | None = None,
) -> dict[str, Any]:
    """默认发布日终账已核对的实验，仅成交存证须由调用方明确选择。"""
    from qrs.experiment.artifacts.publication import publish_external_bundle

    with _snapshot(Path(bundle_dir)) as bundle:
        verified = verify_external_bundle(bundle)
        _parameters(verified)
        meta = verified.meta
        if meta["evidence_tier"] == "trades_only" and not allow_trades_only:
            raise ValueError(
                "缺少完整日终权益，已阻止正式导入。仅需保存成交证据时，"
                "可显式使用 --allow-trades-only，之后可补录原生日终。"
            )
        if meta["engine_id"] == "mt5":
            _verify_mt5_source(
                bundle, verified, settings.storage_root / "mt5_strategies.json"
            )
        return publish_external_bundle(
            settings, registry, bundle, verified, experiment_id=experiment_id
        )


def publication_paths(strategy_id: str, experiment_id: str) -> dict[str, str]:
    """返回当前站点可解析的路径，不把运行机器的端口写入发布回执。"""
    return {
        "strategy_id": strategy_id,
        "strategy_path": "/strategies/" + quote(strategy_id, safe=""),
        "experiment_path": "/experiments/" + quote(experiment_id, safe=""),
    }


def _receipt(
    result: dict[str, Any], verified: VerifiedExternalBundle
) -> dict[str, Any]:
    """将证据等级、原件摘要与每一类非核心缺口带回操作员。"""
    warnings = {
        item["code"]: item for item in [*verified.warnings, *result.get("warnings", [])]
    }
    return {
        **{
            key: verified.meta[key]
            for key in (
                "engine_id",
                "native_run_id",
                "coverage_status",
                "requested_start",
                "requested_end",
                "actual_start",
                "actual_end",
            )
        },
        "curve_basis": (
            "realized_balance" if verified.daily_equity is None else "daily_equity"
        ),
        **result,
        "strategy_id": verified.meta["strategy_id"],
        **(
            publication_paths(verified.meta["strategy_id"], result["experiment_id"])
            if "experiment_id" in result
            else {}
        ),
        "evidence_tier": verified.meta["evidence_tier"],
        "content_digest": verified.content_digest,
        "core_digest": verified.core_digest,
        "warnings": list(warnings.values()),
    }


def attach_external_observations(
    settings: Settings, registry: Registry, run_id: str, bundle_dir: Path
) -> dict[str, Any]:
    """在已登记原件和冻结参数相符时为同一 Run 追加经对账的日终证据。"""
    from qrs.experiment.artifacts.publication import attach_bundle_observations

    with _snapshot(Path(bundle_dir)) as bundle:
        verified = verify_external_bundle(bundle)
        meta = verified.meta
        if meta["evidence_tier"] != "reconciled_daily_equity":
            raise ValueError("补录需要完整的日终证据")
        _parameters(verified)
        if meta["engine_id"] == "mt5":
            _verify_mt5_source(
                bundle, verified, settings.storage_root / "mt5_strategies.json"
            )
        return attach_bundle_observations(settings, registry, run_id, bundle, verified)


def check_stored_core(run: Path, verified: VerifiedExternalBundle) -> None:
    """校验新增归档与后续补录的核心身份，历史 Run 另以原报告与成交摘要校验。"""
    stored = run / "external-bundle"
    if (
        stored.is_dir()
        and verify_external_bundle(stored).core_digest != verified.core_digest
    ):
        raise ValueError("同一 MT5 运行已登记另一份标准包核心证据")


def check_external_import(
    settings: Settings, bundle_dir: Path, *, experiment_id: str | None = None
) -> dict[str, Any]:
    """在登记前检查本机参数模型及 MT5 原件与标准表的一致性。"""
    with _snapshot(Path(bundle_dir)) as bundle:
        verified = verify_external_bundle(bundle)
        if experiment_id is not None:
            from qrs.experiment.artifacts.external_registration import (
                check_planned_external_result,
            )

            check_planned_external_result(settings, experiment_id, verified)
        _parameters(verified)
        if verified.meta["engine_id"] == "mt5":
            _verify_mt5_source(
                bundle, verified, settings.storage_root / "mt5_strategies.json"
            )
        else:
            from qrs.experiment.artifacts.publication import (
                _external_contract,
            )

            _external_contract(settings, verified)
        return _receipt(
            {
                "status": "verified",
                "native_run_id": verified.meta["native_run_id"],
                "strategy_id": verified.meta["strategy_id"],
                "completed_trades": len(verified.trades),
                "sample_days": 0
                if verified.daily_equity is None
                else len(verified.daily_equity),
            },
            verified,
        )
