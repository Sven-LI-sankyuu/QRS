"""公网查询默认读取已审阅的对象，完整只读模式交给工作区查询。"""

import os
import re
from pathlib import Path

from fastapi.responses import JSONResponse
from pydantic import Field, TypeAdapter

from qrs.api.access import public_query_allowed
from qrs.contracts import StrictModel
from qrs.data.query.watch_layouts import LOCAL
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


class PublicRelease(StrictModel):
    """公开发布只列出审阅过的版本、时间、内容摘要与来源实验。"""

    release_id: str = Field(min_length=1)
    created_at: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_experiment_id: str | None = None


def deployment_sections(row):
    """使用同一份公开目录记录生成状态、可用分区与已批准的绩效摘要。"""
    summary = row["summary"]
    sections = {}
    if "detail" in row:
        sections["observation"] = row["detail"]
    if any(
        summary[key] is not None
        for key in ("initial_equity", "latest_equity", "change_percent")
    ):
        sections["performance"] = {
            "deployment_id": summary["deployment_id"],
            "currency": summary["currency"],
            "initial_equity": summary["initial_equity"],
            "equity": summary["latest_equity"],
            "change_percent": summary["change_percent"],
            "return_verified": summary["return_verified"],
            "return_status": summary["return_status"],
            "return_session_date": summary["return_session_date"],
            "as_of": summary["latest_fact_at"],
        }
    if "releases" in row:
        sections["releases"] = row["releases"]
    return sections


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
                if key == "engine":
                    if not isinstance(child, dict) or child.keys() - {
                        "engine_id",
                        "name",
                        "capabilities",
                        "configuration",
                        "extra_metrics",
                        "notes",
                    }:
                        raise ValueError("公开引擎仅允许已审阅的展示描述")
                    verify(child)
                    continue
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
                or row.keys()
                - (
                    {"summary", "detail", "releases"}
                    if domain == "deployments"
                    else {"summary", "detail"}
                )
            ):
                raise ValueError("公开对象身份或字段无效")
            for kind, body in row.items():
                if kind == "releases":
                    verify(body)
                    parsed = TypeAdapter(list[PublicRelease]).validate_python(body)
                    if len({release.release_id for release in parsed}) != len(parsed):
                        raise ValueError("公开发布版本重复")
                    row[kind] = [release.model_dump(mode="json") for release in parsed]
                    continue
                model = schemas[domain][kind == "detail"]
                if not isinstance(body, dict) or set(body) - set(model.model_fields):
                    raise ValueError("公开响应包含领域合同以外的字段")
                if body.get(DOMAINS[domain]) != identity:
                    raise ValueError("公开对象与响应身份不一致")
                if domain == "experiments" and kind == "detail":
                    body["strategy_detail_available"] = bool(
                        objects.get("strategies", {})
                        .get(body.get("strategy_id"), {})
                        .get("detail")
                    )
                    references = body.get("factors", [])
                    # 任一关联不可访问时回到目录，避免把多因子误判为唯一因子。
                    factors = objects.get("factors", {})
                    body["factors"] = (
                        [
                            {"factor_id": key, "name": factors[key]["summary"]["name"]}
                            for key in sorted({ref["factor_id"] for ref in references})
                        ]
                        if all(
                            factors.get(ref["factor_id"], {}).get("detail")
                            for ref in references
                        )
                        else []
                    )
                if domain == "deployments" and kind == "summary":
                    status = body.get("status")
                    if isinstance(status, dict):
                        # 公开副本只保留枚举时段，私有证据及运行安排不随副本发布。
                        status.pop("observers", None)
                        for issue in status.get("health", {}).get("active_issues", []):
                            if issue.get("source") == "observation":
                                issue["code"] = "observation_unverified"
                        report = status.get("readiness")
                        if isinstance(report, dict):
                            status["readiness"] = {
                                "phase": report.get("phase"),
                                "checks": [],
                            }
                verify(body)
                validated = model.model_validate(body)
                row[kind] = validated.model_dump(mode="json")
            if domain == "deployments":
                summary = row["summary"]
                status = summary["status"]
                for body in (status, row.get("detail")):
                    if body is not None and any(
                        body[key] != summary[key]
                        for key in ("deployment_id", "strategy_id", "environment")
                    ):
                        raise ValueError("公开部署摘要、状态和观察的身份必须一致")
                status["capabilities"] = {
                    "candidates": False,
                    "strategy_detail": bool(
                        objects.get("strategies", {})
                        .get(summary["strategy_id"], {})
                        .get("detail")
                    ),
                    "public_sections": list(deployment_sections(row)),
                }
    return objects


def publish_public_view(settings, path):
    """发布本地明确选入并审阅的响应，替换操作不会回读工作区其他对象。"""
    objects = validate_public_view(read_json(path))
    atomic_json(settings.workspace_root / ".qrs/public-view.json", objects)
    return {domain: len(rows) for domain, rows in objects.items()}


def public_response(request):
    """先拒绝业务写入，再按服务端配置分派只读请求。"""
    path = request.url.path
    full_workspace = request.app.state.full_workspace
    if not public_query_allowed(request):
        return JSONResponse({"detail": "公开只读入口禁止业务写入"}, status_code=403)
    if path in {"/api/ops/status", "/api/execution"}:
        return JSONResponse({"detail": "local_only"}, status_code=403)
    if path.startswith("/api/market-watch/") and path.split("/")[3] in LOCAL:
        return JSONResponse({"detail": "local_only"}, status_code=403)
    if path.startswith("/api/terminal/") and not full_workspace:
        return JSONResponse({"detail": "此内容未公开"}, status_code=404)
    if path in {"/api/data-access", "/api/data-status"}:
        return None
    if path.startswith(
        ("/api/data-", "/api/datasets", "/api/sources", "/api/universes")
    ):
        return JSONResponse({"detail": "数据管理仅供本机查询"}, status_code=404)
    if full_workspace and path.endswith("/logs"):
        return JSONResponse({"detail": "运行日志仅供本机查询"}, status_code=403)
    if not full_workspace and path.endswith(
        (
            "/activity",
            "/market-review",
            "/candles",
            "/review-equity",
            "/review-positions",
            "/review-indicators",
            "/review-prices",
            "/review-price-batch",
        )
    ):
        return JSONResponse({"detail": "公开视图未发布决策与逐笔交易"}, status_code=403)
    if full_workspace or path in {
        "/health",
        "/api/runtime-config",
        "/api/distribution",
    }:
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
        from qrs.api.queries.overview_query import experiment_preview, focus_rows

        studies.sort(key=lambda r: (r["created_at"], r["experiment_id"]), reverse=True)
        completed = [r for r in studies if r["status"] == "completed"]
        focus = focus_rows(
            {
                mode: [r for r in completed if r["mode"] == mode][:3]
                for mode in ("backtest", "research")
            }
        )
        overview = OverviewSummary.model_validate(
            {
                "strategy_count": len(strategies),
                "experiment_count": len(studies),
                "dataset_count": None,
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
                    "completed_backtests": sum(
                        r["mode"] == "backtest" for r in completed
                    ),
                    "active_paper": sum(
                        r["environment"] == "paper" and r["lifecycle"] == "active"
                        for r in deployments
                    ),
                    "active_live": sum(
                        r["environment"] == "live" and r["lifecycle"] == "active"
                        for r in deployments
                    ),
                    "deployment_issues": sum(
                        bool(r["status"]["health"]["active_issues"])
                        for r in deployments
                    ),
                    "datasets": None,
                    "dataset_versions": None,
                    "audited_datasets": None,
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
                "recent_backtest_experiments": [
                    experiment_preview(r) for r in focus["backtest"]
                ],
                "recent_factor_experiments": [
                    experiment_preview(r) for r in focus["research"]
                ],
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
                    "data_jobs": None,
                },
            }
        )
        return JSONResponse(overview.model_dump(mode="json"))
    parts = path.strip("/").split("/")
    if (
        len(parts) == 4
        and parts[:2] == ["api", "deployments"]
        and parts[3] in {"status", "performance", "releases"}
    ):
        row = objects.get("deployments", {}).get(parts[2])
        if row:
            status = row["summary"]["status"]
            if parts[3] == "status":
                return JSONResponse(status)
            if parts[3] in status["capabilities"]["public_sections"]:
                revision = request.query_params.get("revision")
                if revision and revision not in {
                    str(status["revision"]),
                    status["data_revision"],
                }:
                    return JSONResponse(
                        {"detail": "已公开的部署版本发生变化"}, status_code=409
                    )
                return JSONResponse(deployment_sections(row)[parts[3]])
    if len(parts) in {2, 3} and parts[0] == "api" and parts[1] in DOMAINS:
        domain = parts[1]
        records = objects.get(domain, {})
        if len(parts) == 2:
            rows = [row["summary"] for row in records.values()]
            if domain == "deployments" and (env := request.query_params.get("env")):
                rows = [r for r in rows if r["environment"] == env]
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


_SENSITIVE = re.compile(
    r"(?:^|_)(?:account(?:_?(?:id|number|no|key|digest|identifier))?|acct(?:_?id)?|"
    r"connection_profile_id|broker_manifest|login|user(?:name)?|authorization|cookie|"
    r"api_?key|access_?key|private_?key|password|passwd|secret|token|credentials?|"
    r"signature|source_code|env_file|directory|path|dsn|webhook)(?:$|_value$)",
    re.I,
)
_EMBEDDED = re.compile(
    r"(?i)(?:\b(?:DU|U|F|DF|I|DI)\d{5,}\b|(?:account[ _-]?(?:id|key|number)|账号|帐号|"
    r"账户号|password|secret|token|api[_-]?key|auth(?:orization)?|bearer)"
    r"\s*[:= ]\s*[^\s,;]+|"
    # 按路径结构识别本地挂载点，保留站内导航、日期和普通网址。
    r"(?:/(?:home|Users)/|(?<![a-z])[A-Z]:[\\/]|file:///|"
    r"(?<![a-z0-9_./-])/(?!(?:api|docs|strategies|factors|experiments|runs|deployments)/)"
    r"[a-z_.-][\w.-]*/)\S+|https?://[^\s/]+:[^\s/]+@\S+)"
)


def mask_workspace(value):
    """保留账户曲线和金额，隐藏嵌套凭证、账号、路径及自由文本中的同一标识。"""
    hidden = set()

    def collect(item):
        """先收集本响应内的身份，防止摘要、说明或字典键重复暴露。"""
        if isinstance(item, dict):
            for key, child in item.items():
                if (
                    key != "login_path"
                    and _SENSITIVE.search(key)
                    and isinstance(child, (str, int))
                    and len(str(child)) >= 5
                ):
                    hidden.add(str(child))
                collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)

    collect(value)
    pattern = (
        re.compile("|".join(map(re.escape, sorted(hidden, key=len, reverse=True))))
        if hidden
        else None
    )

    def clean(item):
        """按原类型返回展示值，授权范围外的明文只保留空占位。"""
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                if (
                    key != "login_path"
                    and _SENSITIVE.search(key)
                    and not (key == "account" and isinstance(child, (dict, list)))
                ):
                    result[key] = "" if isinstance(child, str) else None
                elif key in {
                    "metadata",
                    "source_metadata",
                    "credentials",
                    "environment_variables",
                } and isinstance(child, dict):
                    result[key] = {}
                else:
                    result[clean(key)] = clean(child)
            return result
        if isinstance(item, list):
            return [clean(child) for child in item]
        if isinstance(item, str):
            return _EMBEDDED.sub("•••", pattern.sub("•••", item) if pattern else item)
        return item

    return clean(value)


async def workspace_projection(request, response):
    """只读入口对 JSON 脱敏，固定行情事件逐条发送，异常详情留在本机。"""
    import json

    from starlette.concurrency import run_in_threadpool

    content_type = response.headers.get("content-type", "")
    if (
        request.url.path == "/api/terminal/stream"
        and response.status_code == 200
        and content_type.split(";")[0] == "text/event-stream"
    ):
        return response
    if (
        request.url.path.startswith("/api/terminal/")
        and response.status_code >= 400
        and content_type.startswith("application/json")
    ):
        body = json.loads(b"".join([part async for part in response.body_iterator]))
        code = body.get("detail") if isinstance(body, dict) else None
        allowed = {
            "busy",
            "timeout",
            "upstream_rate",
            "upstream_denied",
            "upstream",
            "upstream_protocol",
            "upstream_transport",
            "internal",
            "window",
            "symbol",
            "interval",
            "batch",
        }
        if isinstance(code, str) and code in allowed:
            delay = response.headers.get("Retry-After", "")
            return JSONResponse(
                {"detail": code},
                status_code=response.status_code,
                headers={"Retry-After": delay}
                if response.status_code == 429 and delay.isdecimal() and len(delay) <= 6
                else {},
            )
    if response.status_code >= 400 or not content_type.startswith("application/json"):
        return JSONResponse(
            {"detail": "只读查询不可用"},
            status_code=response.status_code if response.status_code >= 400 else 403,
        )
    raw = b"".join([part async for part in response.body_iterator])

    def project():
        """大组合的解析和重编码在工作线程进行。"""
        body = json.loads(raw)
        projected = mask_workspace(body)
        # 事件的 path 和 benchmark_path 只含相对期、收益及样本数。
        # 通用脱敏会清掉同名路径字段，仅在事件接口按严格数值模型恢复。
        if (
            request.url.path.endswith("/factors")
            and isinstance(body, dict)
            and body.get("view") == "events"
            and body.get("event_summary") is not None
        ):
            from qrs.factor.query.models import FactorEventPathPoint

            for name in ("path", "benchmark_path"):
                projected["event_summary"][name] = [
                    FactorEventPathPoint.model_validate(point, strict=True).model_dump()
                    for point in body["event_summary"][name]
                ]
        return JSONResponse(projected, status_code=response.status_code)

    return await run_in_threadpool(project)
