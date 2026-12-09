"""公开 HTTP 只读取已审阅的对象投影；列表、详情和关系共用同一可见范围。"""

import os
import re
from pathlib import Path

from fastapi.responses import JSONResponse

from qrs.io import read_json
from qrs.storage.atomic import atomic_json

DOMAINS = {
    "strategies": "strategy_id",
    "factors": "factor_id",
    "experiments": "experiment_id",
    "deployments": "deployment_id",
    "runs": "run_id",
}
ID = re.compile(r"[\w.-]+")
PRIVATE = re.compile(
    r"account_(id|digest|key)|password|secret|credential|token|(^|_)(path|directory|env_file)$|^(broker|execution_policy|source_config|logs|source_code)$",
    re.I,
)


def validate_public_view(objects):
    """只接收逐项审阅的摘要与详情；未同时公开的关联和私有字段明确拒绝。"""
    if not isinstance(objects, dict) or objects.keys() - DOMAINS.keys():
        raise ValueError("公开目录包含未知领域")
    if any(not isinstance(rows, dict) for rows in objects.values()):
        raise ValueError("公开领域需要按身份登记对象")
    allowed = {key: set(objects.get(domain, {})) for domain, key in DOMAINS.items()}
    aliases = {
        "shadow_of": "deployment_id",
        "source_experiment_id": "experiment_id",
        "result_run_id": "run_id",
        "retry_of": "run_id",
        "parent_run_id": "run_id",
    }
    from qrs.api.deployment_schemas import DeploymentDirectoryEntry
    from qrs.deployment.observation.observation_contracts import ObservationView
    from qrs.experiment.query.models import (
        ExecutionSummary,
        ExperimentDetail,
        ExperimentSummary,
    )
    from qrs.factor.query.models import FactorDetail, FactorSummary
    from qrs.strategy.query.models import StrategyDetail, StrategySummary

    schemas = {
        "strategies": (StrategySummary, StrategyDetail),
        "factors": (FactorSummary, FactorDetail),
        "experiments": (ExperimentSummary, ExperimentDetail),
        "runs": (ExecutionSummary, ExecutionSummary),
        "deployments": (DeploymentDirectoryEntry, ObservationView),
    }

    def verify(value):
        """递归核对公开身份，拒绝账户、路径、配置和内部关联。"""
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {
                    "account",
                    "metadata",
                    "source_metadata",
                    "configuration",
                    "config",
                    "source_code",
                    "strategy_parameters",
                    "parameters_summary",
                    "execution",
                    "engine",
                    "data",
                    "portfolio",
                    "cost",
                }:
                    if child:
                        raise ValueError(f"公开投影禁止完整配置或账户字段 {key}")
                    continue
                if key in {
                    "module_path",
                    "account_key",
                    "account_digest",
                } and child in ("", None):
                    continue
                if PRIVATE.search(key):
                    raise ValueError(f"公开响应禁止字段 {key}")
                target = aliases.get(key, key)
                if (
                    target in allowed
                    and child is not None
                    and child not in allowed[target]
                ):
                    raise ValueError(f"公开响应引用未公开的 {key}")
                verify(child)
        elif isinstance(value, list):
            for child in value:
                verify(child)
        elif isinstance(value, str) and re.search(
            r"(^|\s)(?:/|~/|[A-Za-z]:[\\/])(?=\S)", value
        ):
            raise ValueError("公开响应含绝对路径")

    for domain, rows in objects.items():
        for identity, row in rows.items():
            if (
                not isinstance(identity, str)
                or not ID.fullmatch(identity)
                or identity in {".", ".."}
                or not isinstance(row, dict)
                or "summary" not in row
                or row.keys() - {"summary", "detail"}
            ):
                raise ValueError("公开对象身份或字段无效")
            for kind, body in row.items():
                model = schemas[domain][kind == "detail"]
                if not isinstance(body, dict) or set(body) - set(model.model_fields):
                    raise ValueError("公开响应包含领域合同以外的字段")
                if body.get(DOMAINS[domain]) != identity:
                    raise ValueError("公开对象与响应身份不一致")
                verify(body)
                validated = model.model_validate(body)
                if kind == "summary":
                    row[kind] = validated.model_dump(mode="json")
    return objects


def publish_public_view(settings, path):
    """发布本地明确选入并审阅的响应，替换操作不会回读工作区其他对象。"""
    objects = validate_public_view(read_json(path))
    atomic_json(settings.workspace_root / ".qrs/public-view.json", objects)
    return {domain: len(rows) for domain, rows in objects.items()}


def public_response(request, settings):
    """公开读者只获得固定工作区投影；新增路由和未发布工件默认不可见。"""
    path = request.url.path
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        return JSONResponse({"detail": "公开只读入口禁止业务写入"}, status_code=403)
    if path in {"/health", "/api/runtime-config", "/api/distribution"}:
        return None
    configured = os.environ.get("QRS_PUBLIC_WORKSPACE")
    selected = Path(configured).expanduser().resolve() if configured else None
    if selected is None:
        selected = (
            Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
            / "qrs/public-demo"
        )
    objects = {}
    if selected:
        source = selected / ".qrs/public-view.json"
        if configured and not (selected / "qrs-workspace.json").is_file():
            raise ValueError("指定的公开工作区尚未初始化")
        if source.is_file() and (selected / "qrs-workspace.json").is_file():
            objects = validate_public_view(read_json(source))
    if path == "/api/overview":
        from datetime import UTC, datetime

        from qrs.api.queries.overview_models import (
            OverviewFactor,
            OverviewSummary,
            RecentExperimentSummary,
            RecentStrategySummary,
        )

        strategies = [r["summary"] for r in objects.get("strategies", {}).values()]
        factors = [r["summary"] for r in objects.get("factors", {}).values()]
        studies = [r["summary"] for r in objects.get("experiments", {}).values()]
        deployments = [r["summary"] for r in objects.get("deployments", {}).values()]
        recent = [
            {
                **r,
                "deployment_count": sum(
                    d.get("strategy_id") == r["strategy_id"] for d in deployments
                ),
            }
            for r in strategies
        ]
        overview = OverviewSummary.model_validate(
            {
                "strategy_count": len(strategies),
                "experiment_count": len(studies),
                "dataset_count": 0,
                "generated_at": datetime.now(UTC).isoformat(),
                "counts": {
                    "strategies": len(strategies),
                    "factors": len(factors),
                    "backtest_experiments": sum(
                        r["mode"] == "backtest" for r in studies
                    ),
                    "factor_experiments": sum(r["mode"] == "research" for r in studies),
                    "paper_deployments": sum(
                        r.get("environment") == "paper" for r in deployments
                    ),
                    "live_deployments": sum(
                        r.get("environment") == "live" for r in deployments
                    ),
                    "deployment_issues": 0,
                    "datasets": 0,
                    "dataset_versions": 0,
                    "audited_datasets": 0,
                },
                "alerts": [],
                "deployments": [],
                "recent_strategies": [
                    {
                        k: v
                        for k, v in r.items()
                        if k in RecentStrategySummary.model_fields
                    }
                    for r in recent[:10]
                ],
                "recent_experiments": [
                    {
                        k: v
                        for k, v in r.items()
                        if k in RecentExperimentSummary.model_fields
                    }
                    for r in studies[:10]
                ],
                "recent_backtest_experiments": [],
                "recent_factor_experiments": [],
                "recent_factors": [
                    {
                        **{
                            k: v
                            for k, v in r.items()
                            if k in OverviewFactor.model_fields
                        },
                        "themes": r.get("tags", {}).get("theme", []),
                    }
                    for r in factors[:10]
                ],
                "infrastructure": {
                    "markets": [],
                    "data_jobs": {"total": 0, "succeeded": 0, "failed": 0},
                },
            }
        )
        return JSONResponse(overview.model_dump(mode="json"))
    parts = path.strip("/").split("/")
    if len(parts) in {2, 3} and parts[0] == "api" and parts[1] in DOMAINS:
        domain = parts[1]
        records = objects.get(domain, {})
        if len(parts) == 2:
            rows = [row["summary"] for row in records.values()]
            for key in ("strategy_id", "experiment_id", "mode", "status"):
                if value := request.query_params.get(key):
                    rows = [r for r in rows if r.get(key) == value]
            if domain == "experiments":
                try:
                    offset = max(0, int(request.query_params.get("offset", 0)))
                    limit = max(1, min(50, int(request.query_params.get("limit", 50))))
                except ValueError:
                    return JSONResponse({"detail": "分页参数无效"}, status_code=400)
                return JSONResponse(
                    {
                        "items": rows[offset : offset + limit],
                        "total": len(rows),
                        "offset": offset,
                        "limit": limit,
                        "facets": {
                            "strategies": [],
                            "sources": [],
                            "statuses": sorted({r["status"] for r in rows}),
                        },
                    }
                )
            return JSONResponse(rows)
        if detail := records.get(parts[2], {}).get("detail"):
            return JSONResponse(detail)
    return JSONResponse({"detail": "此内容未公开"}, status_code=404)
