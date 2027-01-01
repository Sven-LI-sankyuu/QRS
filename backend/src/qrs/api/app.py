"""创建以 Query Service 为主的 FastAPI 应用。

应用不注册实验创建、普通运行、交易控制或下单路由；受限写入口用于按原配置恢复
已有冷态回测及保存工作区外观偏好，不能接受新的研究参数。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from threading import Lock, Thread
from typing import Annotated, Any, Literal

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Response,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request

from qrs import __version__
from qrs.api.queries import QueryService
from qrs.api.queries.execution import ExecutionDirectory, ExecutionQuery
from qrs.api.queries.overview_models import OverviewAlert, OverviewSummary
from qrs.config import Settings, get_settings
from qrs.data.assets.market_watch import MarketWatchSnapshot, WatchMarket
from qrs.data.query.access import AccessGuide, access_guide
from qrs.data.query.benchmark_models import BenchmarkOverlay
from qrs.data.query.data_status import DataStatus, PublicDataStatus, data_status
from qrs.data.query.market_watch import MarketWatchQuery
from qrs.data.query.terminal import Terminal
from qrs.deployment.query.deployment_history import (
    DeploymentHistoryQuery,
    DeploymentReadView,
)
from qrs.experiment.artifacts.lifecycle import WarmArtifactsUnavailable
from qrs.experiment.artifacts.maintenance import (
    prepare_rehydration,
    process_rehydration_request,
    resume_rehydrations,
)
from qrs.experiment.definition.index import Registry
from qrs.experiment.query.models import ExperimentDetail, ResultComparison
from qrs.factor.query.models import FactorDetail, FactorSummary
from qrs.notifications.query.notifications import NotificationQuery
from qrs.preferences import (
    PreferencesUpdate,
    WorkspacePreferences,
    load_preferences,
    save_preferences,
)
from qrs.strategy.definition.registry import StrategyNotFoundError
from qrs.strategy.query.activity_models import ActivityResponse
from qrs.strategy.query.models import StrategyDetail, StrategySummary
from qrs.strategy.query.review_models import (
    ReviewCandles,
    ReviewCapabilities,
    ReviewEquity,
)

from .access import (
    full_workspace_reader,
    public_readonly,
    readonly_guard,
    redact_access,
    track_access,
)
from .deployment_schemas import (
    AccountControl,
    DeploymentDirectoryEntry,
    DeploymentStatus,
    RuntimeConfig,
)
from .distribution import DistributionInfo, distribution_info
from .terminal import router as terminal_router
from .watch_layouts import router as layouts_router


def create_app(settings: Settings | None = None) -> FastAPI:
    """用显式或默认配置创建查询与冷态恢复 API。"""
    active_settings: Settings
    query_service: QueryService
    deployment_queries: DeploymentHistoryQuery
    notification_query: NotificationQuery
    execution = ExecutionQuery()
    startup_lock = Lock()
    version = (
        os.getenv("QRS_BUILD_ID")
        or hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
    )
    logging.getLogger("uvicorn.access").addFilter(redact_access)

    def bind_workspace() -> None:
        """服务首次启动或直接接收请求时绑定工作区；并发入口共用一次初始化。"""
        nonlocal active_settings, query_service, deployment_queries, notification_query
        with startup_lock:
            if hasattr(application.state, "settings"):
                return
            active_settings = settings or get_settings()
            query_service = QueryService(active_settings, Registry(active_settings))
            deployment_queries = query_service.deployment_query.history
            notification_query = NotificationQuery(active_settings)
            application.state.terminal = Terminal(active_settings)
            application.state.terminal_query = query_service
            application.state.settings = active_settings

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        """服务启动时核验配置并接管已落盘的冷态恢复请求。"""
        bind_workspace()
        if os.environ.get("QRS_ACCESS_MODE") == "public_readonly":
            yield
            return
        from qrs.data.assets.market_watch import MARKETS
        from qrs.data.pipelines.market_watch import WatchCalendar

        for market in WatchMarket:
            catalog = (
                active_settings.config_root
                / "data/benchmark-library"
                / (MARKETS[market].dataset + ".yaml")
            )
            if catalog.is_file():
                WatchCalendar(market, active_settings)
        import exchange_calendars as xcals

        from qrs.deployment.definition.deployment_registry import Deployments
        from qrs.deployment.query.readiness import warm_scheduled_feeds

        if query_service.registry._rows("SELECT feed_id FROM data_feeds LIMIT 1"):
            from qrs.data.query.data_feeds import DataFeedQuery

            # 已登记标准源在就绪前核对索引并预热只读日期缓存，首个目录请求不承担冷读。
            DataFeedQuery(active_settings, query_service.registry).list()
        # 复用已核验的研究索引和定义。保留局部错误的独立展示，不在启动时扫描账户历史。
        summary = query_service.overview(summary_only=True)
        if summary["errors"]:
            logging.getLogger("uvicorn.error").warning(
                "概览摘要预读未完成，受影响区域 %s", list(summary["errors"])
            )
        # 数据目录读取会按区间构建交易所日历，在它之后准备当前市场的默认范围。
        instances = Deployments(active_settings).all()
        for instance in instances:
            xcals.get_calendar(instance.calendar)
        # 仅处理声明了时段的本地数据依赖，不阻塞服务就绪，不读取账户或连接供应商。
        if instances:
            Thread(
                target=warm_scheduled_feeds,
                args=(active_settings, instances),
                name="warm-scheduled-feeds",
                daemon=True,
            ).start()
        Thread(
            target=resume_rehydrations,
            args=(active_settings, query_service.registry),
            name="resume-rehydrations",
            daemon=True,
        ).start()
        try:
            yield
        finally:
            execution.close()

    application = FastAPI(
        lifespan=lifespan,
        dependencies=[Depends(readonly_guard)],
        title="QRS Read API",
        version=__version__,
        description="QRS 只读查询接口，以及冷态确定性回测的受限恢复入口。",
    )

    application.state.full_workspace = full_workspace_reader()
    application.include_router(terminal_router)
    application.include_router(layouts_router)
    if settings is not None:
        bind_workspace()

    @application.middleware("http")
    async def published_scope(request: Request, call_next):
        """公网始终禁止写入与缓存，按服务配置选择已发布资料或工作区查询。"""
        track_access(request, version)
        if not hasattr(application.state, "settings"):
            bind_workspace()
        request.state.deployments = None
        if public_readonly(request):
            from .public_view import public_response

            result = public_response(request)
            if result is None:
                result = await call_next(request)
                if (
                    application.state.full_workspace
                    and request.url.path not in {"/api/data-access", "/api/data-status"}
                    and request.method in {"GET", "POST"}
                    and result.status_code != 204
                ):
                    from .public_view import workspace_projection

                    result = await workspace_projection(request, result)
            result.headers["Cache-Control"] = "private, no-store"
            return result
        if request.url.path.startswith(
            (
                "/api/terminal/",
                "/api/execution",
                "/api/market-watch/",
                "/api/data-",
                "/api/datasets",
                "/api/sources",
                "/api/universes",
            )
        ):
            result = await call_next(request)
            result.headers["Cache-Control"] = "private, no-store"
            return result
        if request.method == "GET" and request.url.path in {
            "/api/strategies",
            "/api/factors",
        }:
            from .queries.catalog_identity import catalog_identity, registry_identity

            identity = (
                catalog_identity(active_settings),
                registry_identity(active_settings),
                request.url.path,
                request.url.query,
                "workspace",
            )
            digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            headers = {"ETag": f'W/"{digest}"', "Cache-Control": "private, no-cache"}
            validators = request.headers.get("if-none-match", "").split(",")
            if any(value.strip() in {"*", headers["ETag"]} for value in validators):
                return Response(status_code=304, headers=headers)
            response = await call_next(request)
            if (
                response.status_code == 200
                and registry_identity(active_settings) == identity[1]
                and catalog_identity(active_settings) == identity[0]
            ):
                response.headers.update(headers)
            return response
        return await call_next(request)

    @application.get("/api/runtime-config", response_model=RuntimeConfig)
    def runtime_config(request: Request) -> dict[str, Any]:
        """由受信本机入口指定访问模式，公网认证在入口监听器执行。"""
        public = public_readonly(request)
        return {
            "access_mode": "public_readonly" if public else "workspace",
            "allow_review": not public or application.state.full_workspace,
            "allow_writes": not public,
            "login_required": public,
            "login_path": "/login" if public else None,
            "market_color_convention": load_preferences(
                active_settings
            ).market_color_convention,
        }

    @application.get("/api/distribution", response_model=DistributionInfo)
    def distribution() -> DistributionInfo:
        """公开版本和分发信息，工作区与公开读者共用。"""
        return distribution_info()

    @application.post("/api/preferences", response_model=WorkspacePreferences)
    def update_preferences(
        request: Request, preferences: PreferencesUpdate
    ) -> WorkspacePreferences:
        """仅工作区入口可持久化外观，公网读者始终拒绝写入。"""
        if request.headers.get("x-quant-reader") == "public":
            raise HTTPException(403, "公网只读入口禁止修改工作区偏好")
        return save_preferences(active_settings, preferences.market_color_convention)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:16888", "http://127.0.0.1:16888"],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )
    application.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

    def observe_read[T](reader: Callable[[], T]) -> T:
        """将观察工件缺失和校验失败转换成可定位的查询错误。"""
        try:
            return reader()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"观察工件不可用：{exc}",
            ) from exc

    @application.get(
        "/api/deployments/{deployment_id}/control", response_model=AccountControl
    )
    def deployment_control(deployment_id: str) -> Any:
        """返回账户停单事实，不建立券商连接。"""
        from qrs.deployment.controls.controls import account_control

        return observe_read(lambda: account_control(active_settings, deployment_id))

    @application.get("/api/deployments/{deployment_id}/shadow-diff")
    def deployment_shadow_diff(deployment_id: str) -> Any:
        """返回已有证据的偏差归因，证据不足保留不可判定状态。"""
        from qrs.deployment.observation.shadow_diff import deployment_shadow_report

        return observe_read(
            lambda: deployment_shadow_report(
                active_settings, deployment_id, stored_only=True
            )
        )

    @application.get("/api/data-access", response_model_exclude_none=True)
    def data_access(request: Request) -> AccessGuide:
        """按请求选择公开目录或本机字段检查，禁止跨入口缓存。"""
        return access_guide(None if public_readonly(request) else active_settings)

    @application.get("/api/data-status", response_model_exclude_none=True)
    def read_data_status(
        request: Request, symbol: str | None = None
    ) -> DataStatus | PublicDataStatus:
        """公网仅构造静态目录，本机按需反查已发布版本。"""
        if public_readonly(request):
            return PublicDataStatus(access=access_guide())
        return observe_read(lambda: data_status(active_settings, symbol))

    @application.get("/api/data-alerts", response_model=list[OverviewAlert])
    def data_alerts(
        request: Request, market: Literal["cn", "us", "commodities"] | None = None
    ):
        """按市场或完整数据页返回本机问题，发布目录不返回运行事实。"""
        if public_readonly(request) and not application.state.full_workspace:
            return []
        return observe_read(lambda: query_service.data_alerts(market))

    @application.get("/api/data-health")
    def read_data_health() -> Any:
        """复用离线诊断，公开摘要不返回本机路径与账户配置。"""
        from qrs.data.query.data_health import data_health

        return observe_read(lambda: data_health(active_settings))

    @application.get("/api/market-watch/sessions")
    def market_watch_sessions(
        market: WatchMarket = WatchMarket.CN,
        dataset: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """返回上一交易日及已有收盘日期，不触发供应商请求。"""
        return observe_read(
            lambda: MarketWatchQuery(
                active_settings, market, dataset_id=dataset, source_id=source
            ).sessions()
        )

    @application.get("/api/market-watch/{market}", response_model=MarketWatchSnapshot)
    def market_watch_snapshot(
        market: WatchMarket,
        session: str | None = None,
        dataset: str | None = None,
        source: str | None = None,
    ) -> MarketWatchSnapshot:
        """读取指定市场的收盘观察，缺少目标日数据时显式返回不可用。"""
        return observe_read(
            lambda: MarketWatchQuery(
                active_settings, market, dataset_id=dataset, source_id=source
            ).snapshot(session)
        )

    @application.get("/api/execution", response_model=ExecutionDirectory)
    def execution_accounts() -> ExecutionDirectory:
        """本机读取独立账户最后提交的控制、持仓及保护，不连接交易进程。"""
        return execution.directory(active_settings)

    @application.get("/api/deployments", response_model=list[DeploymentDirectoryEntry])
    def deployments(
        request: Request, env: str | None = None, strategy_id: str | None = None
    ) -> Any:
        """同一查询投影同时服务部署目录和策略关联部署表。"""
        return observe_read(
            lambda: query_service.deployment_query.summaries(
                env, strategy_id, request.state.deployments
            )
        )

    @application.get("/api/deployments/{deployment_id}/releases")
    def deployment_releases(deployment_id: str) -> Any:
        """历史物理执行仅作为发布来源标识，不改写归属。"""
        return observe_read(
            lambda: query_service.deployment_query.releases(deployment_id)
        )

    @application.get(
        "/api/deployments/{deployment_id}/status", response_model=DeploymentStatus
    )
    def deployment_status(deployment_id: str) -> Any:
        """高频只读状态，与账户历史和收益计算分开。"""
        return observe_read(lambda: query_service.deployment_status(deployment_id))

    @application.get(
        "/api/deployments/{deployment_id}", response_model=DeploymentReadView
    )
    def deployment(deployment_id: str) -> Any:
        """实时读取账户与健康摘要，决策详情和报告按需生成。"""
        return observe_read(
            lambda: deployment_queries.view(
                deployment_id, include_report=False, include_events=False
            )
        )

    @application.get("/api/deployments/{deployment_id}/performance")
    def deployment_performance(
        deployment_id: str,
        revision: str | None = None,
        daily_only: bool = False,
        basis: str = "auto",
        benchmark_ids: str | None = None,
    ) -> Any:
        """按内容版本读取表现，在后端完成选定基准与账户的对齐。"""
        result = observe_read(
            lambda: deployment_queries.performance_view(
                deployment_id,
                revision,
                basis,
                benchmark_ids,
            )
        )
        if daily_only:
            result.pop("points", None)
        return result

    @application.get("/api/deployments/{deployment_id}/allocations")
    def deployment_allocations(deployment_id: str, revision: int | None = None) -> Any:
        """用户加载仓位后再读取完整实际权重历史。"""
        return observe_read(
            lambda: deployment_queries.allocations(deployment_id, revision)
        )

    @application.get("/api/deployments/{deployment_id}/diagnostics")
    def deployment_diagnostics(
        deployment_id: str, view: str = "account", revision: int | None = None
    ) -> Any:
        """按需读取与回测共用的账户、交易和风险诊断。"""
        return observe_read(
            lambda: deployment_queries.diagnostics(deployment_id, view, revision)
        )

    @application.get("/api/deployments/{deployment_id}/benchmarks")
    def deployment_benchmarks(deployment_id: str) -> Any:
        """只读取正式已注册基准，不触发供应商请求。"""
        return observe_read(lambda: deployment_queries.benchmarks(deployment_id))

    @application.get("/api/deployments/{deployment_id}/candidates")
    def deployment_candidates(deployment_id: str, revision: str | None = None) -> Any:
        """展开候选区域后才读取同代完整候选，沿用已发布市场事实。"""
        return observe_read(
            lambda: deployment_queries.candidates(deployment_id, revision)
        )

    @application.get("/api/deployments/{deployment_id}/history")
    def deployment_history(
        deployment_id: str,
        kind: str = "events",
        start: str | None = None,
        end: str | None = None,
        cursor: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=50000),
        revision: int | None = Query(None, ge=1),
        instrument_id: str | None = None,
        include_execution: bool = False,
    ) -> Any:
        """以完整实例为范围分页，观察代更新要求调用者重新取数。"""
        return observe_read(
            lambda: deployment_queries.history(
                deployment_id,
                kind,
                start,
                end,
                cursor,
                limit,
                revision,
                instrument_id,
                include_execution=include_execution,
            )
        )

    @application.get(
        "/api/deployments/{deployment_id}/activity", response_model=ActivityResponse
    )
    def deployment_activity(
        deployment_id: str,
        revision: int | None = Query(None, ge=1),
        through: datetime | None = None,
        start: str | None = None,
        end: str | None = None,
        day: str | None = None,
        instrument_id: str | None = None,
        detail: bool = False,
        fills_only: bool = False,
        cursor: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=500),
    ):
        """固定观察版本的复盘查询只读取本地标准事实。"""
        return observe_read(
            lambda: deployment_queries.activity(
                deployment_id,
                revision,
                through,
                start=start,
                end=end,
                day=day,
                instrument_id=instrument_id,
                detail=detail,
                fills_only=fills_only,
                cursor=cursor,
                limit=limit,
            )
        )

    @application.get("/api/deployments/{deployment_id}/review-indicators")
    def deployment_review_indicators(
        deployment_id: str,
        instrument_id: str,
        interval: str,
        kind: str,
        start: str,
        end: str,
        period: int = Query(20, ge=2, le=500),
        revision: int | None = Query(None, ge=1),
    ):
        """原决策图层与临时参考按来源分别查询。"""
        from qrs.deployment.query.market_review import deployment_review_indicators

        return observe_read(
            lambda: deployment_review_indicators(
                deployment_queries,
                deployment_id,
                revision,
                instrument_id=instrument_id,
                interval=interval,
                kind=kind,
                period=period,
                start=start,
                end=end,
            )
        )

    @application.get("/api/deployments/{deployment_id}/review-prices")
    def deployment_review_prices(
        deployment_id: str,
        instrument_id: str,
        interval: str,
        revision: int | None = Query(None, ge=1),
        start: str | None = None,
        end: str | None = None,
        trades: bool = False,
        base: str | None = None,
    ):
        """按所选标的读取收盘价，可按同一版本附带实际成交方向与笔数。"""
        from qrs.deployment.query.market_review import deployment_review_source
        from qrs.strategy.query.market_review import review_prices

        def read():
            """固定同一观察版本，避免行情与成交跨代。"""
            _, source, published = deployment_review_source(
                deployment_queries, deployment_id, revision
            )
            activity = (
                partial(
                    deployment_queries.activity,
                    deployment_id,
                    revision=published["revision"],
                )
                if trades and source
                else None
            )
            return review_prices(
                active_settings,
                source,
                instrument_id,
                interval,
                start,
                end,
                read_activity=activity,
                base=base,
            )

        return observe_read(read)

    @application.get("/api/deployments/{deployment_id}/review-positions")
    def deployment_review_positions(
        deployment_id: str,
        revision: int | None = Query(None, ge=1),
        mode: str = "auto",
        interval: str | None = None,
        start: str | None = None,
        end: str | None = None,
        at: str | None = None,
        search: str = "",
        focus: str | None = None,
    ):
        """在传输前按统计窗口限制色带规模，完整明细仅按指定时刻读取。"""
        from qrs.deployment.query.market_review import deployment_review_positions

        result = observe_read(
            lambda: deployment_review_positions(
                deployment_queries,
                deployment_id,
                revision,
                mode=mode,
                interval=interval,
                start=start,
                end=end,
                at=at,
                search=search,
                focus=focus,
            )
        )
        # 大账户有数万条快照，在同步查询线程编码，避免阻塞服务的健康检查。
        return JSONResponse(result)

    @application.get(
        "/api/deployments/{deployment_id}/market-review",
        response_model=ReviewCapabilities,
    )
    def deployment_market_review(
        deployment_id: str,
        revision: int | None = Query(None, ge=1),
        instruments: str | None = None,
        interval: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ):
        """读取固定来源能力。仅在显式选择走势时核对这些标的的共同基点。"""
        from qrs.deployment.query.market_review import deployment_review_source
        from qrs.strategy.query.market_review import comparison_capabilities

        def read():
            """基点和可选范围共用同一版原件。"""
            caps, source, _ = deployment_review_source(
                deployment_queries, deployment_id, revision
            )
            return comparison_capabilities(
                active_settings, caps, source, instruments, interval, start, end
            )

        return observe_read(read)

    @application.get(
        "/api/deployments/{deployment_id}/candles", response_model=ReviewCandles
    )
    def deployment_candles(
        deployment_id: str,
        interval: str,
        instrument_id: str | None = None,
        direction: str = "backward",
        revision: int | None = Query(None, ge=1),
        start: str | None = None,
        end: str | None = None,
        limit: int = Query(1000, ge=1, le=2000),
    ):
        """只读本代消费来源的有界同源 K 线。"""
        return observe_read(
            lambda: deployment_queries.candles(
                deployment_id,
                revision,
                interval=interval,
                instrument_id=instrument_id,
                direction=direction,
                start=start,
                end=end,
                limit=limit,
            )
        )

    @application.get(
        "/api/deployments/{deployment_id}/review-equity", response_model=ReviewEquity
    )
    def deployment_review_equity(
        deployment_id: str,
        revision: int | None = Query(None, ge=1),
        resolution: str = "intraday",
        interval: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int = Query(5000, ge=4, le=10000),
    ):
        """读取已观测权益和原资金流核验后的收益。"""
        return observe_read(
            lambda: deployment_queries.review_equity(
                deployment_id,
                revision,
                resolution=resolution,
                interval=interval,
                start=start,
                end=end,
                limit=limit,
            )
        )

    @application.get("/api/deployments/{deployment_id}/snapshot")
    def deployment_snapshot(
        deployment_id: str, day: str, at: str, revision: int = Query(ge=1)
    ) -> Any:
        """读取同一发布版本中仓位图指定的账户快照。"""
        return observe_read(
            lambda: deployment_queries.account_snapshot(
                deployment_id, day, at, revision
            )
        )

    @application.get("/api/deployments/{deployment_id}/report-preview")
    def deployment_report_preview(
        deployment_id: str, revision: int = Query(ge=1)
    ) -> Any:
        """只在读者展开预览时生成交易概况报告。"""
        return observe_read(
            lambda: deployment_queries.report(
                deployment_id,
                "overview",
                view=deployment_queries.view(
                    deployment_id, include_report=False, revision=revision
                ),
            )
        )

    @application.get("/api/deployments/{deployment_id}/reports")
    def deployment_reports(deployment_id: str) -> Any:
        """跨执行版本读取已经生成的同一实例报告。"""
        return observe_read(lambda: deployment_queries.reports(deployment_id))

    @application.get("/api/notifications")
    def notification_status(
        request: Request,
        deployment_id: str | None = None,
        cursor: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        health_only: bool = False,
        source: str = "all",
    ) -> Any:
        """只读脱敏的发送队列状态。"""
        allowed = request.state.deployments
        if allowed is not None:
            if deployment_id is None and len(allowed) == 1:
                deployment_id = next(iter(allowed))
            if deployment_id not in allowed:
                raise HTTPException(404, "需要选择可见的交易实例")
        if deployment_id is not None:
            observe_read(lambda: deployment_queries.registry.get(deployment_id))
        return observe_read(
            lambda: notification_query.page(
                cursor,
                limit,
                deployment_id,
                source=source,
                health_only=health_only,
                overrides=deployment_queries.registry.get(deployment_id).metadata.get(
                    "notifications"
                )
                if deployment_id
                else None,
            )
        )

    @application.exception_handler(WarmArtifactsUnavailable)
    async def warm_artifact_unavailable(
        request: Request, exc: WarmArtifactsUnavailable
    ) -> JSONResponse:
        """明细归档只影响对应请求，保留客户端可识别的状态与缺失清单。"""
        return JSONResponse(
            status_code=200, content={"detail": str(exc), **exc.payload}
        )

    @application.exception_handler(StrategyNotFoundError)
    async def missing_experiment_strategy(
        request: Request, exc: StrategyNotFoundError
    ) -> JSONResponse:
        """实验引用缺失策略属于服务状态冲突，所有查询入口保留明确原因。"""
        return JSONResponse(
            status_code=409,
            content={"detail": f"{exc}。请检查策略注册，并重启或等待后端代码重载。"},
        )

    @application.get("/health")
    async def health(response: Response) -> dict[str, str]:
        """返回查询进程存活状态，业务归属由目录与详情接口校验。"""
        response.headers["X-QRS-Health"] = "api"
        response.headers["X-QRS-API-Build"] = version
        return {"status": "ok"}

    @application.get("/api/sources")
    def sources() -> list[dict[str, object]]:
        """列出数据源能力。"""
        return query_service.sources()

    @application.get("/api/ops/status")
    def runtime_ops_status() -> list[dict[str, Any]]:
        """读取进程单表状态，接口不提供任何启停控制。"""
        from qrs.ops.query import ops_status

        return ops_status(active_settings)

    @application.get("/api/overview", response_model=OverviewSummary)
    def overview(request: Request, summary_only: bool = False) -> dict[str, object]:
        """首屏可单独读取研究与登记摘要，运行健康及告警以完整查询为准。"""
        result = observe_read(
            lambda: query_service.overview(
                local=not public_readonly(request), summary_only=summary_only
            )
        )
        if public_readonly(request):
            result = {
                **result,
                "errors": {},
                "alerts": [],
                "deployments": [],
                "dataset_count": None,
                "infrastructure": {"markets": [], "data_jobs": None},
                "counts": {
                    **result["counts"],
                    "deployment_issues": None,
                    "datasets": None,
                    "dataset_versions": None,
                    "audited_datasets": None,
                    "active_paper": None,
                    "active_live": None,
                },
            }
        return result

    @application.get("/api/strategies", response_model=list[StrategySummary])
    def strategies() -> list[dict[str, object]]:
        """列出策略定义和研究进展。"""
        return query_service.strategies()

    @application.get("/api/lineage/{kind}/{identity}")
    def lineage(
        kind: Literal["strategy", "run", "deployment"], identity: str, request: Request
    ) -> list[dict[str, Any]]:
        """仅工作区和获准登录只读者可查看实际运行与登记关系。"""
        from qrs.strategy.query.lineage import lineage_rows

        if public_readonly(request) and not application.state.full_workspace:
            raise HTTPException(403, "仅工作区可查看运行来源")
        return lineage_rows(query_service.registry, active_settings, kind, identity)

    @application.get("/api/strategies/{strategy_id}", response_model=StrategyDetail)
    def strategy(strategy_id: str, request: Request) -> dict[str, object]:
        """返回策略定义、参数 Schema 和关联实验。"""
        try:
            return query_service.strategy(strategy_id, request.state.deployments)
        except StrategyNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"{exc}。若刚新增或更新策略，请重启后端服务。",
            ) from exc

    @application.get("/api/factors", response_model=list[FactorSummary])
    def factors(
        primary_kind: str | None = None,
        source: Annotated[list[str] | None, Query()] = None,
        theme: Annotated[list[str] | None, Query()] = None,
        method: Annotated[list[str] | None, Query()] = None,
        frequency: str | None = None,
        research_status: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, object]]:
        """按主类、标签、频率、研究状态和文本列出 Factor。"""
        return query_service.factors(
            primary_kind=primary_kind,
            sources=set(source or []),
            themes=set(theme or []),
            methods=set(method or []),
            frequency=frequency,
            research_status=research_status,
            search=search,
        )

    @application.get("/api/factors/{factor_id}", response_model=FactorDetail)
    def factor(factor_id: str) -> dict[str, object]:
        """返回 Factor 当前定义、版本和关联研究。"""
        try:
            return query_service.factor(factor_id)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get("/api/datasets")
    def datasets(all_versions: bool = False) -> list[dict[str, object]]:
        """列出 Dataset revisions。"""
        try:
            return query_service.datasets(all_versions=all_versions)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.get("/api/datasets/{source}/{dataset}/{revision}")
    def dataset_detail(source: str, dataset: str, revision: str) -> Any:
        """完整主体与审计资料只在打开版本详情时读取。"""
        return observe_read(
            lambda: query_service.dataset_detail(source, dataset, revision)
        )

    @application.get("/api/data-catalog")
    def data_catalog() -> dict[str, Any]:
        """一次取得来源能力与独立资产池目录。"""
        return {
            "sources": query_service.sources(),
            "universes": query_service.universes(),
        }

    @application.get("/api/data-feeds")
    def data_feeds() -> list[dict[str, Any]]:
        """仅返回供应商与主题目录，不夹带主体数组和样本。"""
        from qrs.data.query.data_feeds import DataFeedQuery

        return observe_read(
            lambda: DataFeedQuery(active_settings, query_service.registry).list()
        )

    @application.get("/api/data-feeds/{feed_id}")
    def data_feed_detail(
        feed_id: str,
        revision: str | None = None,
        q: str = "",
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
        symbol: str | None = None,
    ) -> dict[str, Any]:
        """打开抽屉后按精确版本读取主体检索、合并历史和有界样本。"""
        from qrs.data.query.data_feeds import DataFeedQuery

        return observe_read(
            lambda: DataFeedQuery(active_settings, query_service.registry).detail(
                feed_id,
                revision=revision,
                q=q,
                offset=offset,
                limit=limit,
                symbol=symbol,
            )
        )

    @application.get("/api/data-pipelines")
    def data_pipelines() -> dict[str, Any]:
        """分别投影数据新鲜度、调度存活与最近尝试。"""
        from qrs.data.query.data_operations import DataOperationsQuery

        return observe_read(
            lambda: DataOperationsQuery(
                active_settings, query_service.registry
            ).pipelines()
        )

    @application.get("/api/data-runs")
    def data_runs(
        active_only: bool = True,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        pipeline_id: str | None = None,
        state: str | None = None,
        manual_only: bool = False,
        group_failures: bool = False,
        recent_days: int | None = Query(None, ge=1, le=3650),
        q: str | None = None,
        sort_by: str = "started_at",
        sort_desc: bool = True,
    ) -> dict[str, Any]:
        """分页读取当前或历史数据尝试，默认排除已替代失败。"""
        from qrs.data.query.data_operations import DataOperationsQuery

        return observe_read(
            lambda: DataOperationsQuery(active_settings, query_service.registry).runs(
                active_only=active_only,
                offset=offset,
                limit=limit,
                pipeline_id=pipeline_id,
                state=state,
                manual_only=manual_only,
                group_failures=group_failures,
                recent_days=recent_days,
                q=q,
                sort_by=sort_by,
                sort_desc=sort_desc,
            )
        )

    @application.get("/api/data-jobs")
    def data_jobs() -> Any:
        """统一读取获取与定时维护的已索引作业。"""
        from qrs.data.query.data_operations import DataOperationsQuery

        return observe_read(
            lambda: DataOperationsQuery(active_settings, query_service.registry).jobs()
        )

    @application.get("/api/universes")
    def universes() -> list[dict[str, object]]:
        """列出版本化 Universe 工件。"""
        return query_service.universes()

    @application.get("/api/data-ingestions")
    def data_ingestions() -> list[dict[str, object]]:
        """列出暂存获取进度，不触发下载和恢复。"""
        return query_service.data_ingestions()

    @application.get("/api/data-maintenance")
    def data_maintenance() -> list[dict[str, Any]]:
        """只读返回已定义维护任务的目标和证据。"""
        from qrs.data.query.data_maintenance import maintenance_summaries

        return observe_read(lambda: maintenance_summaries(active_settings))

    @application.get("/api/datasets/{source}/{dataset}/{revision}/sample")
    def dataset_sample(source: str, dataset: str, revision: str) -> dict[str, object]:
        """返回已登记版本的有界来源样本。"""
        try:
            return query_service.dataset_sample(source, dataset, revision)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="数据版本未登记") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.get("/api/experiments")
    def experiments(
        group: str | None = None,
        tag: str | None = None,
        mode: str | None = None,
        strategy_id: str | None = None,
        status: str | None = None,
        source_id: str | None = None,
        q: str | None = None,
        start: str | None = None,
        end_exclusive: str | None = None,
        functional_kind: str | None = None,
        business_family: str | None = None,
        sort_by: str = "created_at",
        sort_desc: bool = True,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=50),
    ) -> dict[str, Any]:
        """在服务端筛选并分页，返回轻量目录及全类别筛选项。"""
        try:
            return query_service.experiment_page(
                group=group,
                tag=tag,
                mode=mode,
                strategy_id=strategy_id,
                status=status,
                source_id=source_id,
                q=q,
                start=start,
                end_exclusive=end_exclusive,
                functional_kind=functional_kind,
                business_family=business_family,
                offset=offset,
                limit=limit,
                sort_by=sort_by,
                sort_desc=sort_desc,
            )
        except StrategyNotFoundError:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get(
        "/api/experiments/{experiment_id}", response_model=ExperimentDetail
    )
    def experiment(experiment_id: str) -> dict[str, object]:
        """返回冻结实验合同、参数方案和执行记录。"""
        try:
            return query_service.experiment(experiment_id)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get("/api/results/compare", response_model=ResultComparison)
    def result_comparison(
        experiment_id: Annotated[list[str], Query(min_length=1, max_length=8)],
        variant: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, object]:
        """比较最多八个 Experiment 的代表参数方案。"""
        try:
            return query_service.result_comparison(experiment_id, variant)
        except StrategyNotFoundError:
            raise
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/runs")
    def runs(experiment_id: str | None = None) -> list[dict[str, object]]:
        """列出 Runs，可按 Experiment 过滤。"""
        return query_service.runs(experiment_id)

    @application.get("/api/runs/{run_id}")
    def run(run_id: str) -> dict[str, object]:
        """返回 Run 配置、指标与工件清单。"""
        try:
            return query_service.run(run_id)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.post(
        "/api/runs/{run_id}/rehydrate", status_code=status.HTTP_202_ACCEPTED
    )
    def run_rehydrate(
        run_id: str, background_tasks: BackgroundTasks, response: Response
    ) -> dict[str, Any]:
        """校验并异步恢复已有冷态回测，不接受任何研究参数。"""
        try:
            payload = prepare_rehydration(
                active_settings, query_service.registry, run_id
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if payload.pop("already_running"):
            response.status_code = status.HTTP_200_OK
        else:
            background_tasks.add_task(
                process_rehydration_request,
                active_settings,
                query_service.registry,
                run_id,
            )
        return payload

    @application.get("/api/runs/{run_id}/equity")
    def run_equity(
        run_id: str, limit: int = Query(default=5000, ge=1, le=50_000)
    ) -> list[dict[str, object]]:
        """返回 Run 的净值和回撤时序。"""
        try:
            return query_service.run_equity(run_id, limit)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get("/api/runs/{run_id}/diagnostics")
    def run_diagnostics(
        run_id: str,
        view: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(500, ge=1, le=500),
    ) -> dict[str, object]:
        """按名称返回现场计算的账户、交易或风险诊断。"""
        try:
            return query_service.run_diagnostics(
                run_id, view, offset=offset, limit=limit
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.get("/api/runs/{run_id}/logs")
    def run_logs(run_id: str) -> dict[str, object]:
        """读取有界日志，供成功或失败运行的按需执行审计。"""
        try:
            return query_service.run_logs(run_id)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get(
        "/api/runs/{run_id}/benchmarks", response_model=list[BenchmarkOverlay]
    )
    def run_benchmarks(
        run_id: str, benchmark_id: str | None = None
    ) -> list[dict[str, object]]:
        """默认返回已审计基准目录，指定一项时计算该曲线。"""
        try:
            return query_service.run_benchmarks(
                run_id, () if benchmark_id is None else (benchmark_id,)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get("/api/runs/{run_id}/factors")
    def run_factors(
        run_id: str,
        view: str | None = None,
        output_key: str | None = None,
        stage: str | None = None,
        label_key: str | None = None,
        segment: str | None = None,
        method: str | None = None,
        start: str | None = None,
        end: str | None = None,
        instrument_id: str | None = None,
        left_output_key: str | None = None,
        right_output_key: str | None = None,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=5000, ge=1, le=50_000),
    ) -> dict[str, object]:
        """兼容旧响应，并为新调用返回具名、类型化和可分页的研究视图。"""
        try:
            if view is not None:
                return query_service.run_factor_view(
                    run_id,
                    view,
                    output_key=output_key,
                    stage=stage,
                    label_key=label_key,
                    segment=segment,
                    method=method,
                    start=start,
                    end=end,
                    instrument_id=instrument_id,
                    left_output_key=left_output_key,
                    right_output_key=right_output_key,
                    offset=offset,
                    limit=limit,
                )
            return {
                "metrics": query_service.run_factor_metrics(run_id),
                "values": query_service.run_factors(run_id, limit),
            }
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/runs/{run_id}/weights")
    def run_weights(
        run_id: str,
        limit: int = Query(default=5000, ge=1, le=50_000),
        offset: int = Query(default=0, ge=0),
    ) -> list[dict[str, object]]:
        """返回 Run 的滚动目标权重。"""
        try:
            return query_service.run_weights(run_id, limit, offset)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @application.get("/api/runs/{run_id}/optimizer-diagnostics")
    def run_optimizer_diagnostics(
        run_id: str, limit: int = Query(default=5000, ge=1, le=50_000)
    ) -> list[dict[str, object]]:
        """返回组合优化的滚动输入摘要、权重和求解状态。"""
        try:
            return query_service.run_optimizer_diagnostics(run_id, limit)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def experiment_run(
        experiment_id: str, variant: str | None, purpose: str = "result"
    ) -> str:
        """所有实验子路由先锁定冻结方案归属。"""
        try:
            return query_service.experiment_result_run(
                experiment_id, variant, purpose=purpose
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @application.get("/api/experiments/{experiment_id}/diagnostics")
    def experiment_diagnostics(
        experiment_id: str,
        view: str,
        variant: str | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(500, ge=1, le=500),
    ) -> Any:
        """直接读取实验所选方案的标准诊断。"""
        return run_diagnostics(
            experiment_run(experiment_id, variant), view, offset, limit
        )

    @application.get(
        "/api/experiments/{experiment_id}/activity", response_model=ActivityResponse
    )
    def experiment_activity(
        experiment_id: str,
        variant: str | None = None,
        start: str | None = None,
        end: str | None = None,
        day: str | None = None,
        instrument_id: str | None = None,
        detail: bool = False,
        fills_only: bool = False,
        cursor: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=500),
    ):
        """从实验选中的成功运行读取摘要与日期明细，不触发恢复。"""
        try:
            return query_service.run_activity(
                experiment_run(experiment_id, variant),
                start=start,
                end=end,
                day=day,
                instrument_id=instrument_id,
                detail=detail,
                fills_only=fills_only,
                cursor=cursor,
                limit=limit,
            )
        except (KeyError, FileNotFoundError) as error:
            raise HTTPException(404, str(error)) from error
        except (ValueError, RuntimeError) as error:
            raise HTTPException(409, str(error)) from error

    @application.get("/api/experiments/{experiment_id}/review-indicators")
    def experiment_review_indicators(
        experiment_id: str,
        instrument_id: str,
        interval: str,
        kind: str,
        start: str,
        end: str,
        period: int = Query(20, ge=2, le=500),
        variant: str | None = None,
    ):
        """原决策图层与临时参考按来源分别查询。"""
        from qrs.experiment.query.market_review import run_review_indicators

        return observe_read(
            lambda: run_review_indicators(
                query_service,
                experiment_run(experiment_id, variant),
                instrument_id=instrument_id,
                interval=interval,
                kind=kind,
                period=period,
                start=start,
                end=end,
            )
        )

    @application.get("/api/experiments/{experiment_id}/review-prices")
    def experiment_review_prices(
        experiment_id: str,
        instrument_id: str,
        interval: str,
        variant: str | None = None,
        start: str | None = None,
        end: str | None = None,
        trades: bool = False,
        base: str | None = None,
    ):
        """按所选标的读取收盘价，可按同一版本附带实际成交方向与笔数。"""
        from qrs.experiment.query.activity import price_activity
        from qrs.experiment.query.market_review import run_review_source
        from qrs.strategy.query.market_review import review_prices

        def read():
            """解析一次变体，行情与成交共用同一运行。"""
            run_id = experiment_run(experiment_id, variant)
            _, source = run_review_source(query_service, run_id, check_equity=False)
            activity = price_activity(query_service, run_id) if trades else None
            return review_prices(
                active_settings,
                source,
                instrument_id,
                interval,
                start,
                end,
                read_activity=activity,
                base=base,
            )

        return JSONResponse(observe_read(read))

    @application.get("/api/experiments/{experiment_id}/review-price-batch")
    def experiment_review_price_batch(
        experiment_id: str,
        instruments: str,
        interval: str,
        variant: str | None = None,
        start: str | None = None,
        end: str | None = None,
        trades: bool = False,
        base: str | None = None,
    ):
        """按同一窗口分批读取收盘价及成交，保留各标的独立起点。"""
        import json

        from qrs.experiment.query.activity import price_activity
        from qrs.experiment.query.market_review import run_review_source
        from qrs.strategy.query.market_review import review_price_batch

        def read():
            """解析一次变体，行情与成交共用同一运行。"""
            run_id = experiment_run(experiment_id, variant)
            _, source = run_review_source(query_service, run_id, check_equity=False)
            activity = price_activity(query_service, run_id) if trades else None
            return review_price_batch(
                active_settings,
                source,
                json.loads(instruments),
                interval,
                start,
                end,
                read_activity=activity,
                base=base,
            )

        return JSONResponse(observe_read(read))

    @application.get("/api/experiments/{experiment_id}/review-positions")
    def experiment_review_positions(
        experiment_id: str,
        variant: str | None = None,
        mode: str = "auto",
        start: str | None = None,
        end: str | None = None,
        at: str | None = None,
        search: str = "",
        focus: str | None = None,
    ):
        """在传输前按统计窗口限制色带规模，完整明细仅按指定时刻读取。"""
        from qrs.experiment.query.market_review import run_review_positions

        return JSONResponse(
            observe_read(
                lambda: run_review_positions(
                    query_service,
                    experiment_run(experiment_id, variant),
                    mode=mode,
                    start=start,
                    end=end,
                    at=at,
                    search=search,
                    focus=focus,
                )
            )
        )

    @application.get(
        "/api/experiments/{experiment_id}/market-review",
        response_model=ReviewCapabilities,
    )
    def experiment_market_review(
        experiment_id: str,
        variant: str | None = None,
        instruments: str | None = None,
        interval: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ):
        """读取固定来源能力。仅在显式选择走势时核对这些标的的共同基点。"""
        from qrs.experiment.query.market_review import run_review_source
        from qrs.strategy.query.market_review import comparison_capabilities

        def read():
            """基点和可选范围共用同一版原件。"""
            caps, source = run_review_source(
                query_service, experiment_run(experiment_id, variant)
            )
            return comparison_capabilities(
                active_settings, caps, source, instruments, interval, start, end
            )

        return observe_read(read)

    @application.get(
        "/api/experiments/{experiment_id}/candles", response_model=ReviewCandles
    )
    def experiment_candles(
        experiment_id: str,
        interval: str,
        instrument_id: str | None = None,
        direction: str = "backward",
        variant: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int = Query(1000, ge=1, le=2000),
    ):
        """从冻结数据池按窗口读取完整 OHLCV，保持原有收益口径。"""
        return observe_read(
            lambda: query_service.run_candles(
                experiment_run(experiment_id, variant),
                interval=interval,
                instrument_id=instrument_id,
                direction=direction,
                start=start,
                end=end,
                limit=limit,
            )
        )

    @application.get(
        "/api/experiments/{experiment_id}/review-equity", response_model=ReviewEquity
    )
    def experiment_review_equity(
        experiment_id: str,
        variant: str | None = None,
        resolution: str = "intraday",
        start: str | None = None,
        end: str | None = None,
        limit: int = Query(5000, ge=4, le=10000),
    ):
        """从实际权益观测读取日终或日内路径，不插值。"""
        return observe_read(
            lambda: query_service.run_intraday_equity(
                experiment_run(experiment_id, variant),
                resolution=resolution,
                start=start,
                end=end,
                limit=limit,
            )
        )

    @application.get("/api/experiments/{experiment_id}/weights")
    def experiment_weights(
        experiment_id: str,
        variant: str | None = None,
        limit: int = Query(5000, ge=1, le=50000),
        offset: int = Query(0, ge=0),
    ) -> Any:
        """读取所选方案的真实仓位工件。"""
        return run_weights(experiment_run(experiment_id, variant), limit, offset)

    @application.get("/api/experiments/{experiment_id}/benchmarks")
    def experiment_benchmarks(
        experiment_id: str, variant: str | None = None, benchmark_id: str | None = None
    ) -> Any:
        """读取适配器可用的基准。"""
        return run_benchmarks(experiment_run(experiment_id, variant), benchmark_id)

    @application.get("/api/experiments/{experiment_id}/logs")
    def experiment_logs(experiment_id: str, variant: str | None = None) -> Any:
        """失败方案同样允许读取最近执行日志。"""
        return run_logs(experiment_run(experiment_id, variant, "audit"))

    @application.post("/api/experiments/{experiment_id}/rehydrate", status_code=202)
    async def experiment_rehydrate(
        experiment_id: str,
        request: Request,
        background_tasks: BackgroundTasks,
        response: Response,
        variant: str | None = None,
    ) -> Any:
        """仅恢复原方案已存在的冷态工件，不接受新参数。"""
        if await request.body() or set(request.query_params) - {"variant"}:
            raise HTTPException(400, "恢复只接受已冻结方案标识，不接受请求正文或新参数")
        return run_rehydrate(
            experiment_run(experiment_id, variant, "cold"), background_tasks, response
        )

    @application.get("/api/experiments/{experiment_id}/factors")
    def experiment_factors(
        experiment_id: str,
        variant: str | None = None,
        view: str | None = None,
        output_key: str | None = None,
        stage: str | None = None,
        label_key: str | None = None,
        segment: str | None = None,
        method: str | None = None,
        start: str | None = None,
        end: str | None = None,
        instrument_id: str | None = None,
        left_output_key: str | None = None,
        right_output_key: str | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(5000, ge=1, le=50000),
    ) -> Any:
        """因子统计结果与策略回测使用同一实验身份。"""
        from qrs.factor.query.factor_query import factor_report_scope

        with factor_report_scope():
            return run_factors(
                experiment_run(experiment_id, variant),
                view,
                output_key,
                stage,
                label_key,
                segment,
                method,
                start,
                end,
                instrument_id,
                left_output_key,
                right_output_key,
                offset,
                limit,
            )

    return application


app = create_app()
