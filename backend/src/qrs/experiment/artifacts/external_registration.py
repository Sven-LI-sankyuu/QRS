"""登记冻结的外部研究条件，并核对随后出现的同一次真实执行。"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from pydantic import Field, StrictFloat, StrictInt, StrictStr, field_validator

from qrs.config import Settings
from qrs.contracts import JsonValue, RunMode, StrictModel
from qrs.data.assets.contracts import PlannedExternalDatasetRef
from qrs.experiment.artifacts import validate_bundle
from qrs.experiment.artifacts.external_bundle import (
    VerifiedExternalBundle,
    publication_paths,
)
from qrs.experiment.definition.contracts import ExperimentContract, PerformanceConfig
from qrs.experiment.definition.index import Registry
from qrs.io import (
    file_lock,
    publish_json,
    read_json,
    read_yaml,
    write_yaml,
)
from qrs.storage.locking import exclusive_lock
from qrs.strategy.definition.mt5 import mt5_registrations
from qrs.strategy.definition.registry import get_strategy, validate_parameters

PLAN_FILE = "external-plan.json"
PLAN_LOCK = ".external-plan.lock"
PLAN_ID_PREFIX = "exp-external-plan-"
_PLAN_ID = re.compile(PLAN_ID_PREFIX + r"[0-9a-f]{64}\Z")
_SHA256 = r"^[0-9a-f]{64}$"
_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"


class ExternalExperimentPlan(StrictModel):
    """在运行前记录一组研究条件；日历日期和时间区均由操作者显式提供。"""

    schema_version: Literal["1.0", "1.1"]
    name: str = Field(min_length=1, pattern=r"\S")
    hypothesis: str = Field(min_length=1, pattern=r"\S")
    description: str = Field(min_length=1, pattern=r"\S")
    engine_id: str = Field(pattern=_ID)
    strategy_id: str = Field(pattern=_ID)
    parameters: dict[str, JsonValue]
    market: str = Field(pattern=r"^\S+$")
    symbol: str | None = Field(default=None, pattern=r"^\S+$")
    symbols: list[str] | None = None
    universe: list[str] | None = None
    timeframe: str = Field(pattern=r"^\S+$")
    requested_start: str
    requested_end: str
    time_basis: Literal["utc", "server_clock"]
    initial_capital: StrictInt | StrictFloat | StrictStr
    currency: str = Field(pattern=r"^[A-Z][A-Z0-9]{2,11}$")
    currency_decimals: StrictInt = Field(ge=0, le=18)
    cost_model: dict[str, JsonValue] = Field(min_length=1)
    model_sha256: str = Field(pattern=_SHA256)
    dataset_id: str | None = Field(default=None, pattern=r"\S")
    performance: PerformanceConfig | None = None
    replicate_key: str | None = Field(default=None, pattern=r"^\S+$")

    @field_validator("performance", mode="before")
    @classmethod
    def validate_performance(cls, value: object) -> object:
        """禁止为事前绩效评价悄悄选择频率或无风险利率。"""
        if value is not None and (
            not isinstance(value, dict)
            or set(value) != {"periods_per_year", "annual_risk_free_rate"}
            or type(value["periods_per_year"]) is not int
            or type(value["annual_risk_free_rate"]) not in (int, float)
        ):
            raise ValueError("外部计划须完整冻结年化频率及无风险利率")
        return value


def _canonical(value: object) -> str:
    """生成要求有限数、固定键顺序的内容身份。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _digest(value: object) -> str:
    """计算冻结 JSON 的 SHA-256。"""
    return sha256(_canonical(value).encode()).hexdigest()


def _mt5_cost(cost: dict[str, Any]) -> dict[str, Any]:
    """统一原生测试器数字费率的文本精度，保持三个真实成本条件固定。"""
    if (
        set(cost) != {"execution_model", "commission_per_lot", "slippage_basis"}
        or not isinstance(cost["execution_model"], str)
        or not cost["execution_model"].strip()
        or cost["slippage_basis"] != "unknown_without_counterfactual_quote"
    ):
        raise ValueError("MT5 计划须冻结真实的报价模型、每手佣金及滑点证据口径")
    commission: Decimal = validate_bundle.decimal(
        cost["commission_per_lot"], "commission_per_lot"
    )
    if commission < 0:
        raise ValueError("MT5 计划佣金须为非负金额")
    return {**cost, "commission_per_lot": commission}


def _normalized_plan(value: dict[str, Any]) -> dict[str, Any]:
    """核对时钟和账户条件，并用统一形式记录日期与定点金额。"""
    tools = validate_bundle
    tools.scan_json(value)
    plan = ExternalExperimentPlan.model_validate(value).model_dump(
        mode="json", exclude_none=True
    )
    clock = plan["time_basis"]
    start, end = (
        tools.timestamp(plan[key], clock, key)
        for key in ("requested_start", "requested_end")
    )
    if start >= end:
        raise ValueError("外部计划结束时间必须晚于开始时间")
    tools.symbols(plan)
    if plan["schema_version"] == "1.0" and "symbol" not in plan:
        raise ValueError("v1.0 计划须声明单品种")
    precision = plan["currency_decimals"]
    capital = tools.money(plan["initial_capital"], precision, "initial_capital")
    if capital <= 0:
        raise ValueError("外部计划需要正的期初资金")
    major, minor = divmod(capital, 10**precision)
    plan.update(
        requested_start=start.isoformat(),
        requested_end=end.isoformat(),
        initial_capital=f"{major}.{minor:0{precision}d}" if precision else str(major),
    )
    if plan["engine_id"].casefold() == "mt5":
        if (
            plan["engine_id"] != "mt5"
            or clock != "server_clock"
            or start != start.normalize()
            or end != end.normalize()
        ):
            raise ValueError("MT5 计划须以源测试器的服务器日历全日边界登记")
        if plan.get("dataset_id", plan["symbol"]) != plan["symbol"]:
            raise ValueError("MT5 计划的数据集身份采用所测试的券商品种")
        _mt5_cost(plan["cost_model"])
        if plan.get("performance") not in (
            None,
            {"periods_per_year": 240, "annual_risk_free_rate": 0},
        ):
            raise ValueError("MT5 的已核验日终采用原查询的 240 期和零无风险利率")
    return plan


def _frozen_registration(settings: Settings, plan: dict[str, Any]) -> str | None:
    """确认策略与执行器已登记，并返回需冻结的原生专家身份。"""
    from qrs.experiment.artifacts.publication import (
        _external_strategy_parameters,
    )

    if plan["engine_id"] != "mt5":
        _external_strategy_parameters(settings, plan)
        return None
    strategy_id = plan["strategy_id"]
    definition, _, _ = get_strategy(strategy_id)
    native = mt5_registrations().get(strategy_id)
    if (
        native is None
        or "mt5" not in definition.backtest_engines
        or RunMode.BACKTEST not in definition.compatibility.modes
        or plan["timeframe"] not in definition.compatibility.frequencies
        or plan["market"].casefold()
        not in {x.casefold() for x in definition.compatibility.markets}
    ):
        raise ValueError("MT5 计划须匹配已登记专家、市场和周期")
    if _canonical(validate_parameters(strategy_id, plan["parameters"])) != _canonical(
        plan["parameters"]
    ) or any(item is None for item in plan["parameters"].values()):
        raise ValueError("MT5 计划须显式给出全部由登记模型校验的实际参数")
    from qrs.strategy.definition.mt5_build import verify_build

    folder = settings.storage_root / "native_models" / plan["model_sha256"]
    verify_build(folder, plan["model_sha256"])
    if type(native).model_validate(read_json(folder / "registration.json")) != native:
        raise ValueError("事前实验的原生构建与登记身份不一致")
    return native.program


def _planned_contract(frozen: dict[str, Any], created: datetime) -> ExperimentContract:
    """根据唯一计划内容构造标准实验合同，此时没有运行证据。"""
    plan = frozen["plan"]
    revision = _digest(frozen)
    start, end = (
        datetime.fromisoformat(plan[key])
        for key in ("requested_start", "requested_end")
    )
    model_source = "mt5-model" if plan["engine_id"] == "mt5" else "external-model"
    return ExperimentContract(
        schema_version="3.0",
        name=plan["name"],
        hypothesis=plan["hypothesis"],
        description=plan["description"],
        strategy_id=plan["strategy_id"],
        engine=plan["engine_id"],
        mode=RunMode.BACKTEST,
        data=PlannedExternalDatasetRef(
            engine_id=plan["engine_id"],
            dataset_id=_dataset_identity(plan),
            revision=revision,
            parameters_sha256=_digest(plan["parameters"]),
            symbols=validate_bundle.symbols(plan),
            start=start.date(),
            end_exclusive=end.date() + timedelta(days=end.time() != time()),
            frequency=plan["timeframe"],
        ),
        strategy_parameters=plan["parameters"],
        resolved_variants=[plan["parameters"]],
        performance=PerformanceConfig.model_validate(plan["performance"])
        if "performance" in plan
        else None,
        experiment_id=PLAN_ID_PREFIX + revision,
        created_at=created,
        code_revision=f"{model_source}:sha256:{plan['model_sha256']}",
        source_config=PLAN_FILE,
    )


def _dataset_identity(meta: dict[str, Any]) -> str:
    """沿用 MT5 券商品种与通用外部数据集的有效身份。"""
    if meta["engine_id"] == "mt5":
        return str(meta["symbol"])
    symbols = ",".join(validate_bundle.symbols(meta))
    return str(meta.get("dataset_id") or f"{meta['engine_id']}:{symbols}")


def _load_plan(
    settings: Settings, experiment_id: str
) -> tuple[ExperimentContract, dict[str, Any]]:
    """只读检查登记文件、冻结哈希和标准合同仍然相符。"""
    if not _PLAN_ID.fullmatch(experiment_id):
        raise ValueError("须提供外部事前登记的实验编号")
    root = settings.experiments_root / experiment_id
    frozen = read_json(root / PLAN_FILE)
    plan_file = root / "experiment.yaml"
    contract = ExperimentContract.model_validate(read_yaml(plan_file))
    if (
        (set(frozen) - {"source"})
        not in (
            {"plan", "mt5_program"},
            {"plan", "mt5_program", "plugins", "qrs_code_revision"},
        )
        or _digest(frozen) != experiment_id[len(PLAN_ID_PREFIX) :]
        or _normalized_plan(frozen["plan"]) != frozen["plan"]
        or contract.experiment_id != experiment_id
        or contract != _planned_contract(frozen, contract.created_at)
    ):
        raise ValueError("登记文件和冻结外部实验合同不一致")
    if "plugins" in frozen:
        reference = read_json(root / "source_ref.json")
        if (
            reference.get("code_revision") != frozen["qrs_code_revision"]
            or reference.get("plugins") != frozen["plugins"]
        ):
            raise ValueError("外部实验的插件及平台源码指针不一致")
    return contract, frozen


def register_external_experiment(
    settings: Settings,
    registry: Registry,
    plan: dict[str, Any],
    *,
    plan_path: Path | None = None,
) -> dict[str, Any]:
    """原子发布实验计划、登记标准查询摘要；相同计划重试保留原登记时间。"""
    from qrs.experiment.artifacts.publication import (
        _PublicationRegistryTransaction,
    )

    normalized = _normalized_plan(plan)
    if normalized["engine_id"] == "qrs_parity":
        raise ValueError("该回放引擎已归档，历史实验可继续查询")
    frozen = {
        "plan": normalized,
        "mt5_program": _frozen_registration(settings, normalized),
    }
    from qrs.io import detect_code_revision
    from qrs.storage.plugin_snapshots import freeze_plugins, plugin_references

    plugins = freeze_plugins(settings, identities=plugin_references(normalized))
    if plugins:
        frozen["plugins"] = plugins
        frozen["qrs_code_revision"] = detect_code_revision(
            settings.backend_root, workspace=settings.workspace_root is not None
        )
    if settings.workspace_root:
        from qrs.workspace_git import freeze_evidence

        frozen["source"] = freeze_evidence(settings, plan_path, plugins)
    pending = _planned_contract(frozen, datetime.now(UTC))
    root = settings.experiments_root
    destination = root / pending.experiment_id
    with (
        file_lock(registry.run_lock_path, shared=True),
        exclusive_lock(root / PLAN_LOCK, wait=True),
    ):
        if destination.exists():
            saved, existing = _load_plan(settings, pending.experiment_id)
            if _canonical(existing) != _canonical(frozen):
                raise ValueError("外部计划编号已用于不同的合同")
        else:
            saved = pending
        with TemporaryDirectory(dir=root, prefix=".external-plan-") as temporary:
            staging = Path(temporary) / "experiment"
            created = not destination.exists()
            attempted = False
            if created:
                publish_json(staging / PLAN_FILE, frozen)
                write_yaml(staging / "experiment.yaml", saved.model_dump(mode="json"))
                if plugins:
                    from qrs.storage.source_snapshots import (
                        write_source_reference,
                    )

                    write_source_reference(
                        settings,
                        staging,
                        frozen["qrs_code_revision"],
                        plan_path=plan_path,
                    )
                    if read_json(staging / "source_ref.json").get("plugins") != plugins:
                        raise ValueError("冻结期间插件定义发生变化")
                (staging / "runs").mkdir()
                staging.rename(destination)
            try:
                with registry._connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    index = _PublicationRegistryTransaction(
                        registry.settings, connection
                    )
                    try:
                        registered = index.get_experiment_path(saved.experiment_id)
                    except KeyError:
                        attempted = True
                        index.register_experiment(saved, destination)
                    else:
                        if created or registered != destination:
                            raise ValueError("外部计划编号与既有登记归属冲突")
            except Exception:
                if created:
                    destination.rename(staging)
                if attempted:
                    registry._write_factor_indexes()
                raise
    indexed = registry.get_experiment(saved.experiment_id)
    return {
        **publication_paths(saved.strategy_id, saved.experiment_id),
        "experiment_id": saved.experiment_id,
        "created_at": saved.created_at.isoformat(),
        "status": indexed["status"],
        "registration_basis": "prospective_plan",
        "plan_sha256": _digest(frozen),
        "engine_id": normalized["engine_id"],
        "model_sha256": normalized["model_sha256"],
    }


def check_planned_external_result(
    settings: Settings, experiment_id: str, verified: VerifiedExternalBundle
) -> ExperimentContract:
    """只读核对标准包与原登记的身份、输入、边界、资金、费用和模型。"""
    contract, frozen = _load_plan(settings, experiment_id)
    plan = frozen["plan"]
    meta = verified.meta
    tools = validate_bundle
    mismatches = []
    for key in (
        "strategy_id",
        "engine_id",
        "market",
        "timeframe",
        "time_basis",
        "currency",
        "currency_decimals",
        "model_sha256",
        "parameters",
        "cost_model",
        "performance",
    ):
        if key == "performance":
            equal = plan.get(key) == meta.get(key)
        elif key == "cost_model" and plan["engine_id"] == meta["engine_id"] == "mt5":
            equal = _mt5_cost(plan[key]) == _mt5_cost(meta[key])
        else:
            equal = _canonical(plan.get(key)) == _canonical(meta.get(key))
        if not equal:
            mismatches.append(key)
    if tools.symbols(meta) != tools.symbols(plan):
        mismatches.append("symbols")
    if _dataset_identity(meta) != _dataset_identity(plan):
        mismatches.append("dataset_id")
    for key in ("requested_start", "requested_end"):
        incoming = tools.timestamp(meta[key], meta["time_basis"], key)
        if incoming.isoformat() != plan[key]:
            mismatches.append(key)
    key = "initial_capital"
    if tools.money(meta[key], plan["currency_decimals"], key) != tools.money(
        plan[key], plan["currency_decimals"], key
    ):
        mismatches.append(key)
    if mismatches:
        raise ValueError("外部标准包与已冻结事前计划字段不同: " + ", ".join(mismatches))
    if frozen["mt5_program"] != _frozen_registration(settings, plan):
        raise ValueError("当前 MT5 专家与登记时专家不同")
    if meta["engine_id"] == "mt5":
        native = str(meta["native_run_id"])
        if not re.fullmatch(r"[1-9][0-9]{0,19}", native):
            raise ValueError("MT5 原生运行编号无效")
    from qrs.experiment.artifacts.publication import _external_identity

    _, run_id = _external_identity(meta)
    assert_external_run_owner(settings, experiment_id, run_id, planned=True)
    return contract


def assert_external_run_owner(
    settings: Settings, experiment_id: str, run_id: str, *, planned: bool = False
) -> None:
    """核实同一原生执行只有一个归属，并识别掉电留下的已发布工件。"""
    root = settings.experiments_root
    possible = root.glob(f"*/runs/{run_id}/run.yaml")
    artifact_owners = {path.parents[2].name for path in possible}
    if settings.registry_path.is_file():
        uri = settings.registry_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            owners = connection.execute(
                "SELECT experiment_id FROM runs WHERE run_id GLOB ?", (run_id,)
            )
            artifact_owners.update(row[0] for row in owners)
            if planned:
                parent = connection.execute(
                    "SELECT path FROM experiments WHERE experiment_id=?",
                    (experiment_id,),
                ).fetchone()
                if parent is None or Path(parent[0]) != root / experiment_id:
                    raise ValueError("事前计划须先在平台登记")
                conflicting = connection.execute(
                    "SELECT run_id FROM runs WHERE experiment_id=? "
                    "AND run_id NOT GLOB ?",
                    (experiment_id, run_id),
                ).fetchone()
                if conflicting:
                    raise ValueError(
                        "事前实验已绑定一次不同的原生运行；复验请新建事前计划"
                    )
    elif planned:
        raise ValueError("事前计划须先在平台登记")
    if artifact_owners - {experiment_id}:
        raise ValueError("相同外部原生执行已归档在其他实验，禁止改挂或重复发布")
    if planned and any(
        not path.parent.match(run_id)
        for path in (root / experiment_id / "runs").glob("*/run.yaml")
        if not path.parent.name.startswith(".")
    ):
        raise ValueError("事前实验已保存一次不同的原生运行；复验请新建事前计划")
