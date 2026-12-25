"""只从已发布的 Deployment 工件读取连续账户事实。

查询固定观察代和各源水位，账户净值与实际持仓覆盖完整业务区间；源 Run 仅作为
来源明细。该模块不读取交易源数据库，不建立券商连接。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from typing import Any

from qrs.config import Settings
from qrs.data.instruments.calendar import session_clock, session_date
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.observation.account_report import AccountReport
from qrs.deployment.observation.deployment_performance import (
    account_performance,
    performance_session_cutoff,
    snapshot_available,
    unique_account_snapshots,
)
from qrs.deployment.observation.observation_contracts import (
    ObservationView,
    read_generation,
)

from .trading_history import TradingHistory


def _event_available(row: dict[str, Any], through: datetime) -> bool:
    """判断动作和其记录是否都已在截止时刻出现。"""
    return (
        datetime.fromisoformat(
            row.get("decision_at")
            or row.get("broker_at")
            or row.get("at")
            or row["recorded_at"]
        )
        <= through
        and datetime.fromisoformat(row.get("observed_at") or row["recorded_at"])
        <= through
    )


def _clock_boundary(instance: Deployment, cutoff: datetime) -> tuple[str, bool]:
    """交易日与收盘界限可改变历史缺口，即使期间没有新账户快照。"""
    clock = min(datetime.now(UTC), cutoff)
    value = session_clock(clock, instance.calendar, instance.timezone)["value"]
    return value[0], value[1]


class DeploymentReadView(ObservationView):
    """保留现有观察合同，提供独立于健康心跳的历史读取身份。"""

    deployment: dict[str, Any] = {}
    history_version: str = ""
    market_revision: int | None = None
    status_state: dict[str, Any] = {}
    extensions: list[dict[str, Any]] = []


def _archive_paused_strategy_issues(view: DeploymentReadView, paused_at: str) -> None:
    """保留暂停前已停策略的原故障，只移出已辨认的历史执行来源。"""
    before = datetime.fromisoformat(paused_at)
    sources = {"service", "watchdog"}
    archived = []
    current = []
    for issue in view.health.get("issues", []):
        if (
            issue["source"] in sources
            and issue["code"] == "producer_failed"
            and issue.get("run_id") == view.run_id
            and issue.get("release_id")
            and issue["release_id"] == view.health.get("release_id")
            and issue.get("observed_at")
            and datetime.fromisoformat(issue["observed_at"]) <= before
        ):
            archived.append(issue)
        else:
            current.append(issue)
    if not archived:
        return
    times = {issue["source"]: issue["observed_at"] for issue in archived}
    services = view.health.get("services", {})
    recorded = {
        name: service
        for name, service in services.items()
        if name in times
        and service.get("state") == "failed"
        and service.get("source_updated_at") == times[name]
    }
    view.health["recorded_issues"] = archived
    view.health["issues"] = current
    view.health["recorded_services"] = recorded
    view.health["services"] = {
        name: service for name, service in services.items() if name not in recorded
    }


def _cutoff_candidate_quotes(
    candidates: list[dict[str, Any]], through: datetime, subscriptions_known: bool
) -> None:
    """保留候选名单，移除截止后报价及无法在截止前证明的观察状态。"""
    for row in candidates:
        if not subscriptions_known:
            row["observed"] = None
        price_at = row.get("price_at")
        if price_at and datetime.fromisoformat(price_at) > through:
            row.update(
                price=None,
                price_at=None,
                previous_close=None,
                previous_close_date=None,
                change_percent=None,
                price_reason="截止时刻前的报价未归档",
            )


class DeploymentHistoryQuery:
    """为 CLI、网页和通知提供同一个长期账户结果。"""

    def __init__(self, settings: Settings, benchmarks: Callable | None = None) -> None:
        """绑定登记与独立查询根目录。"""
        self.settings = settings
        self.registry = Deployments(settings)
        self.root = settings.storage_root / "deployment_views"
        self._history = TradingHistory()
        self._benchmarks = benchmarks

    @cached_property
    def _benchmark_query(self):
        """独立 CLI 读者延迟构造一个查询服务，整个读者生命周期复用。"""
        from qrs.data.assets.index import DataIndex
        from qrs.data.query.benchmarks import BenchmarkQuery

        return BenchmarkQuery(self.settings, DataIndex(self.settings))

    def published(
        self, deployment_id: str, revision: int | None = None
    ) -> dict[str, Any]:
        """核对当前登记与观察代，控制状态立即生效，不依赖页面缓存。"""
        instance = self.registry.get(deployment_id)
        view = read_generation(self.root / deployment_id)
        if revision is not None and revision != view["revision"]:
            for path in sorted(
                (self.root / deployment_id / "generations").glob("*/manifest.json"),
                reverse=True,
            ):
                try:
                    candidate = read_generation(
                        self.root / deployment_id, generation=path.parent.name
                    )
                except FileNotFoundError:
                    if not path.parent.exists():
                        continue
                    raise
                if candidate["revision"] == revision:
                    view = candidate
                    break
            else:
                from qrs.deployment.observation.review_index import (
                    context_identity,
                    index_directory,
                    retained_view,
                )
                from qrs.io import read_json

                root = index_directory(self.settings, deployment_id)
                pointer = root / "latest.json"
                ready = read_json(pointer) if pointer.exists() else {}
                if ready.get("revision") != revision or ready.get(
                    "context_sha256"
                ) != context_identity(self.settings, deployment_id):
                    raise ValueError(
                        "Deployment 观察代已更新且不再保留，请刷新后重新分页"
                    )
                view = retained_view(root, deployment_id, ready)
        if type(instance).model_validate(view["instance"]) != instance:
            from qrs.deployment.definition.strategy_binding import (
                validate_bound_observation,
            )

            validate_bound_observation(self.registry, instance, view["instance"])
        return view

    def list_deployments(self, allowed: set[str] | None = None) -> list[dict[str, Any]]:
        """列出用户创建的实例，未发布结果明确标记为待观察。"""
        result = []
        for instance in (
            self.registry.all()
            if allowed is None
            else (self.registry.get(i) for i in sorted(allowed))
        ):
            directory = self.root / instance.deployment_id
            result.append(
                {
                    **instance.model_dump(mode="json"),
                    "lifecycle": self.registry.control(instance.deployment_id)["state"],
                    "published": (directory / "latest.json").exists(),
                }
            )
        return result

    def rows(
        self,
        deployment_id: str,
        kind: str,
        revision: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        """固定一代清单，按每个源自己的水位读取稳定事实。"""
        return deepcopy(
            self._rows(
                deployment_id, kind, self.published(deployment_id, revision), start, end
            )
        )

    def _rows(
        self,
        deployment_id: str,
        kind: str,
        view: dict[str, Any],
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        """以请求已固定的清单读取事实，避免并发查询穿越观察代。"""
        return self._select_history(deployment_id, kind, view, start, end)[1]

    def _select_history(
        self,
        deployment_id: str,
        kind: str,
        view: dict[str, Any],
        start: str | None = None,
        end: str | None = None,
        instrument_id: str | None = None,
    ) -> tuple[tuple, list[dict[str, Any]]]:
        """返回历史内容及身份，发布水位和业务截止对每个请求生效。"""
        if kind not in {"snapshots", "events", "prices"}:
            raise ValueError("Deployment 历史类别无效")

        for value in (start, end):
            if value:
                date.fromisoformat(value)
        generated_at = datetime.fromisoformat(view["generated_at"])
        watermarks = view["source_watermarks"]
        snapshot_digests = set(view["snapshot_digests"])
        partitions = []
        rows = []
        for path in sorted(
            (self.root / deployment_id / "history").glob(f"*/{kind}.parquet")
        ):
            if start and path.parent.name < start or end and path.parent.name > end:
                continue
            identity, candidates, digests = self._history.partition(
                path, instrument_id if kind == "prices" else None
            )
            # 文件替换必须重读，但新观察追加到同一分区不应使旧观察的复盘失效。
            selected = hashlib.sha256()
            count = len(rows)
            for index, row in enumerate(candidates):
                source = row["source_run_id"]
                if source != "account-snapshot":
                    watermark = watermarks.get(source)
                    if (
                        watermark is None
                        or row["source_sequence"] > watermark["sequence"]
                    ):
                        continue
                elif row["source_digest"] not in snapshot_digests:
                    continue
                if datetime.fromisoformat(row["observed_at"]) <= generated_at and (
                    instrument_id is None or row.get("instrument_id") == instrument_id
                ):
                    rows.append(row)
                    if digests is not None:
                        selected.update(digests[index])
            if len(rows) > count:
                partitions.append(
                    (path, selected.digest() if digests is not None else identity)
                )
        rows.sort(
            key=lambda row: (
                row.get("at") or row.get("decision_at") or row["recorded_at"],
                row["source_run_id"],
                row["source_sequence"],
                row["row_key"],
            )
        )
        instance = self.registry.bounded(deployment_id)
        if instance.end_exclusive is not None:
            rows = [
                row
                for row in rows
                if row["kind"] == "fee"
                or datetime.fromisoformat(
                    row.get("at")
                    or row.get("broker_at")
                    or row.get("decision_at")
                    or row["recorded_at"]
                )
                < instance.end_exclusive
            ]
        return tuple(partitions), rows

    def _unique_snapshots(
        self, deployment_id: str, published: dict[str, Any], day: str | None = None
    ) -> list[dict[str, Any]]:
        """在相同文件和可见行上复用快照归并，继续拒绝冲突快照。"""
        partitions, rows = self._select_history(
            deployment_id, "snapshots", published, day, day
        )
        key = "snapshots", partitions, tuple(row["row_key"] for row in rows)
        return self._history.result(key, lambda: unique_account_snapshots(rows))

    def snapshots(
        self, deployment_id: str, revision: int | None = None
    ) -> list[dict[str, Any]]:
        """同一账户同一快照只计算一次，冲突金额和数量必须暴露。"""
        return deepcopy(
            self._unique_snapshots(
                deployment_id, self.published(deployment_id, revision)
            )
        )

    def view(
        self,
        deployment_id: str,
        *,
        include_report: bool = True,
        include_events: bool = True,
        revision: int | None = None,
    ) -> DeploymentReadView:
        """取得完整账户及最新执行背景，暂停状态不冒充交易健康。"""
        published = self.published(deployment_id, revision)
        state = self.status(deployment_id)
        digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        key = (
            "view",
            deployment_id,
            published["revision"],
            digest,
            include_report,
            include_events,
        )
        view = self._history.result(
            key,
            lambda: self._view(
                deployment_id,
                published,
                state,
                include_report,
                include_events,
            ),
        ).model_copy(deep=True)

        from qrs.deployment.observation.review_index import ready_revision

        view.market_revision = ready_revision(self.settings, deployment_id, published)
        return view

    def _view(
        self,
        deployment_id: str,
        published: dict[str, Any],
        state: dict[str, Any],
        include_report: bool,
        include_events: bool,
    ) -> DeploymentReadView:
        """先裁掉延迟明细，再验证轻量合同；最新账户只读取摘要明确指定的一日。"""
        instance = self.registry.get(deployment_id)
        bindings = sorted(published["bindings"], key=lambda r: r["created_at"])
        latest = bindings[-1]["run_id"] if bindings else None
        raw_view = published["execution_view"]
        if not include_report and not include_events:
            raw_view = {
                **raw_view,
                "candidates": [],
                "orders": [],
                "executions": [],
                "decisions": [],
                "strategy": {
                    key: value
                    for key, value in raw_view["strategy"].items()
                    if key not in {"prepared", "instruments"}
                },
            }
        view = DeploymentReadView.model_validate(raw_view)
        as_of = published["account_summary"]["as_of"]
        if view.account.get("as_of") == as_of:
            if (
                view.account.get("equity") != published["account_summary"]["equity"]
                or view.account.get("currency") != instance.currency
            ):
                raise ValueError("最新账户端点与同代摘要的金额或币种不一致")
            snapshots = [
                {"at": as_of, "account": view.account, "positions": view.positions}
            ]
        else:
            day = session_date(as_of, instance.calendar, instance.timezone)
            snapshots = [
                row
                for row in self._unique_snapshots(deployment_id, published, day)
                if row["at"] == as_of
            ]
        if not snapshots:
            raise ValueError("Deployment 尚无账户快照")
        snapshot = snapshots[-1]
        view.account = deepcopy(snapshot["account"])
        view.account["cash_activity_estimates"] = published["execution_view"][
            "account"
        ].get("cash_activity_estimates", [])
        view.positions = deepcopy(snapshot["positions"])
        view.deployment_id = deployment_id
        view.strategy_id = instance.strategy_id
        view.trading_name = instance.name
        view.instance = instance.model_dump(mode="json")
        from qrs.deployment.definition.summary import DeploymentSummary

        view.deployment = DeploymentSummary.from_deployment(instance).model_dump(
            mode="json"
        )
        control = self.registry.control(deployment_id)
        view.lifecycle = control["state"]
        view.source_watermarks = published["source_watermarks"]
        view.source_sequence = published["revision"]
        view.view_id = str(published["revision"])
        view.created_at = instance.started_at.isoformat()
        view.generated_at = published["generated_at"]
        view.as_of = snapshot["at"]
        view.calendar, view.timezone = instance.calendar, instance.timezone
        view.session_date = session_date(
            view.as_of, instance.calendar, instance.timezone
        )
        bounded = self.registry.bounded(deployment_id)
        cutoff = datetime.fromisoformat(view.generated_at)
        if bounded.end_exclusive is not None:
            cutoff = min(cutoff, bounded.end_exclusive - timedelta(microseconds=1))
        day, after_close = _clock_boundary(bounded, cutoff)
        end = bounded.end_exclusive.isoformat() if bounded.end_exclusive else ""
        history_revision = published.get("history_revision", view.source_sequence)
        view.history_version = f"{history_revision}:{day}:{int(after_close)}:{end}"
        if include_events or include_report:
            events = self._rows(deployment_id, "events", published)
            executions = {
                row["exec_id"]: row for row in events if row["kind"] == "execution"
            }
            fees = {row["exec_id"] for row in events if row["kind"] == "fee"}
            view.executions = deepcopy(list(executions.values()))
            view.orders = published["orders"]
            view.strategy["fee_pending_count"] = len(set(executions) - fees)
            view.decisions = deepcopy(
                [row for row in events if row["kind"] == "decision"][-200:]
            )
        else:
            view.orders, view.executions, view.decisions = [], [], []
        view.strategy["allocated_capital"] = None
        view.strategy["capital_basis"] = "account_equity"
        view.status_state = state
        view.extensions = state["extensions"]
        view.history_version = state["data_revision"]
        raw = dict(view.health)
        if view.observation_source == "broker":
            raw.update(
                phase="running"
                if raw["broker_health"]["healthy"]
                else "runner_stopped",
                runtime_state="ARMED" if raw["armed"] else "DISARMED",
                last_market_minute=None,
                last_strategy_minute=None,
                incomplete_transactions=None,
            )
            view.strategy.update(
                equity=view.account.get("equity"),
                cash=view.account["cash_by_currency"].get(instance.currency),
                position_count=len(view.positions),
                market=None,
            )
        legacy_status = {
            "ok": "healthy",
            "degraded": "degraded",
            "stale": "stale",
            "offline": "unknown",
        }[state["health"]["status"]]
        view.health = raw | {
            "status": state["lifecycle"]
            if state["lifecycle"] != "active"
            else legacy_status,
            "can_open": state["execution_gate"]["state"] == "armed",
            "observer": {
                "state": state["health"]["status"],
                "age_seconds": None,
                "healthy": state["health"]["status"] == "ok",
                "error_type": None,
                "service_healthy": view.observation_source in {"execution", "broker"}
                and state["health"]["status"] not in {"stale", "offline"},
                "updated_at": state["health"]["observer_updated_at"],
                "scope": "current" if latest is not None else "unassigned",
                "monitored_run_id": latest,
                **({"fact_run_id": view.run_id} if view.run_id is not None else {}),
            },
        }
        view.report = (
            self.report(deployment_id, "overview", view=view)
            if include_report
            else None
        )
        return view

    def status(self, deployment_id: str) -> dict[str, Any]:
        """高频状态只读取发布清单和心跳，不扫描账户历史。"""
        from .trading_status import TradingStatusQuery

        status = TradingStatusQuery(self.settings).status(deployment_id)
        status["data_revision"] += ":twr-v1"
        return status

    def account_snapshot(
        self, deployment_id: str, day: str, at: str, revision: int
    ) -> dict[str, Any]:
        """按仓位图已经选定的同一时刻返回唯一实际快照。"""
        published = self.published(deployment_id, revision)
        snapshots = self._unique_snapshots(deployment_id, published, day)
        snapshot = next((row for row in snapshots if row["at"] == at), None)
        if snapshot is None:
            raise KeyError("指定版本与日期没有对应的账户快照")
        return {
            "revision": published["revision"],
            "at": snapshot["at"],
            "positions_complete": snapshot["account"].get("positions_complete"),
            "positions": snapshot["positions"],
        }

    def history(
        self,
        deployment_id: str,
        kind: str = "events",
        start: str | None = None,
        end: str | None = None,
        cursor: int = 0,
        limit: int = 100,
        revision: int | None = None,
        instrument_id: str | None = None,
        include_execution: bool = False,
    ) -> dict[str, Any]:
        """按 Trading 完整期间分页，固定观察代，返回总量与来源编号。"""
        if cursor < 0 or not 1 <= limit <= 50000:
            raise ValueError("Deployment 分页无效")
        published = self.published(deployment_id, revision)
        _, rows = self._select_history(
            deployment_id, kind, published, start, end, instrument_id
        )
        result = {
            "revision": published["revision"],
            "source_sequence": published["revision"],
            "total": len(rows),
            "rows": rows[cursor : cursor + limit],
            "next_cursor": cursor + limit if cursor + limit < len(rows) else None,
        }
        if kind == "events" and include_execution:
            instance = self.registry.bounded(deployment_id)
            orders = []
            for order in published["orders"]:
                if (
                    instance.end_exclusive is not None
                    and datetime.fromisoformat(order["decision_at"])
                    >= instance.end_exclusive
                ):
                    continue
                day = session_date(
                    order["decision_at"], instance.calendar, instance.timezone
                )
                if (start is None or day >= start) and (end is None or day <= end):
                    orders.append(order)
            executions = {
                row["exec_id"]: row for row in rows if row["kind"] == "execution"
            }
            fee_rows = (
                self._rows(deployment_id, kind, published) if start or end else rows
            )
            confirmed = {row["exec_id"] for row in fee_rows if row["kind"] == "fee"}
            result["execution"] = {
                "orders": orders,
                "executions": list(executions.values()),
                "fee_pending_count": len(set(executions) - confirmed),
            }
        return result

    def activity(self, deployment_id: str, revision=None, through=None, **filters):
        """同代窗口摘要与日期分页复用完整历史，避开最近二百条视图。"""
        from qrs.deployment.query.activity import deployment_activity

        return deployment_activity(self, deployment_id, revision, through, **filters)

    def review(self, deployment_id: str, revision=None):
        """核对本代实际消费的单资产行情与权益观测能力。"""
        from qrs.deployment.query.market_review import deployment_review_source

        return deployment_review_source(self, deployment_id, revision)[0]

    def candles(self, deployment_id: str, revision=None, **filters):
        """只读同代冻结来源，按真实 K 线区间关联活动。"""
        from qrs.deployment.query.market_review import deployment_review_candles

        return deployment_review_candles(self, deployment_id, revision, **filters)

    def review_equity(self, deployment_id: str, revision=None, **filters):
        """复用已有资金流核验后的账户路径，不重新估算资金事实。"""
        from qrs.deployment.query.market_review import deployment_review_equity

        return deployment_review_equity(self, deployment_id, revision, **filters)

    def performance(
        self,
        deployment_id: str,
        session: str | None = None,
        through: datetime | None = None,
        revision: int | None = None,
        include_allocations: bool = True,
        *,
        evidence_through: datetime | None = None,
        include_estimate: bool = True,
        include_estimated_allocations: bool = True,
    ) -> dict[str, Any]:
        """按发布代及业务截止读取两种表现，由同一规则选择展示口径。"""
        published = self.published(deployment_id, revision)
        return self._performance(
            deployment_id,
            published,
            session,
            through,
            include_allocations,
            evidence_through=evidence_through,
            include_estimate=include_estimate,
            include_estimated_allocations=include_estimated_allocations,
        )

    def performance_view(
        self,
        deployment_id: str,
        revision: str | None = None,
        basis: str = "auto",
        benchmark_ids: str | None = None,
        *,
        summary_only: bool = False,
        resolved_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按内容版本复用完整历史计算，状态轮询不触发 Parquet 读取。"""
        from .trading_performance import performance_view

        state = (
            resolved_status
            if resolved_status is not None
            else self.status(deployment_id)
        )
        if state["deployment_id"] != deployment_id:
            raise ValueError("账户绩效与部署状态身份不一致")
        numeric_revision = int(revision) if revision and revision.isdigit() else None
        published = self.published(
            deployment_id,
            numeric_revision if numeric_revision is not None else state["revision"],
        )
        token = (
            state["data_revision"]
            if numeric_revision is None
            else str(numeric_revision)
        )
        payload = self._history.result(
            ("performance-view-base", deployment_id, token),
            lambda: self._performance(
                deployment_id,
                published,
                include_allocations=True,
            ),
        )
        selected = tuple(dict.fromkeys(filter(None, (benchmark_ids or "").split(","))))
        if len(selected) > 8:
            raise ValueError("最多选择八项基准")

        def aligned() -> dict[str, Any]:
            """仅对明确选择的基准执行共同区间重定基。"""
            overlays = (
                [
                    item
                    for item in self.benchmarks(deployment_id)
                    if item["benchmark_id"] in selected
                ]
                if selected
                else []
            )
            if len(overlays) != len(selected):
                raise ValueError("基准标识不存在或没有适用的读取能力")
            overlays.sort(key=lambda item: selected.index(item["benchmark_id"]))
            result = performance_view(payload, basis, overlays)
            result.pop("allocations", None)
            result["data_revision"] = token
            return result

        result = self._history.result(
            ("performance-view", deployment_id, token, basis, selected), aligned
        )
        if summary_only:
            return {
                key: result[key]
                for key in (
                    "equity",
                    "initial_equity",
                    "change_percent",
                    "return_verified",
                    "as_of",
                )
            }
        return deepcopy(result)

    def _performance(
        self,
        deployment_id: str,
        published: dict[str, Any],
        session: str | None = None,
        through: datetime | None = None,
        include_allocations: bool = True,
        *,
        evidence_through: datetime | None = None,
        include_estimate: bool = True,
        include_estimated_allocations: bool = True,
        include_observation_points: bool = False,
    ) -> dict[str, Any]:
        """共享同一发布范围的实际计算，另外核验手工估算的外部输入。"""
        instance = self.registry.bounded(deployment_id)
        cutoff = datetime.fromisoformat(published["generated_at"])
        if through is not None:
            if through.tzinfo is None:
                raise ValueError("Deployment 绩效截止时刻必须包含时区")
            cutoff = min(cutoff, through)
        if session is not None:
            session_end = performance_session_cutoff(instance, session)
            cutoff = min(cutoff, session_end)
        if instance.end_exclusive is not None:
            cutoff = min(cutoff, instance.end_exclusive - timedelta(microseconds=1))
        known = cutoff
        if evidence_through is not None:
            if evidence_through.tzinfo is None or evidence_through < cutoff:
                raise ValueError("补证截止须带时区且不早于业务截止")
            known = min(
                datetime.fromisoformat(published["generated_at"]), evidence_through
            )
        snapshot_partitions, snapshot_rows = self._select_history(
            deployment_id, "snapshots", published
        )
        if session:
            snapshot_rows = [
                row
                for row in snapshot_rows
                if session_date(row["at"], instance.calendar, instance.timezone)
                <= session
            ]
        snapshots = [row for row in snapshot_rows if snapshot_available(row, cutoff)]
        event_partitions, event_rows = self._select_history(
            deployment_id, "events", published
        )
        events = [
            row
            for row in event_rows
            if _event_available(row, cutoff)
            and (
                not row.get("broker_at")
                or datetime.fromisoformat(row["broker_at"]) <= cutoff
            )
        ]
        day, after_close = _clock_boundary(instance, cutoff)
        sources = [
            source
            for source in published.get("statement_sources", [])
            if datetime.fromisoformat(source["received_at"]) <= known
        ]
        from qrs.deployment.observation.statement_sources import (
            execution_events,
            expected_report_date,
            performance_facts,
        )

        expected_day = expected_report_date(instance, cutoff)
        return_periods, fills = performance_facts(self.settings, instance, sources)
        evidence = (
            self.cash_flow_verification(
                instance,
                published,
                max(datetime.fromisoformat(row["at"]) for row in snapshots),
                cutoff,
            )
            if snapshots
            else None
        )
        key = (
            "performance",
            cutoff,
            known,
            include_observation_points,
            instance.model_dump_json(),
            session,
            day,
            after_close,
            expected_day,
            snapshot_partitions,
            event_partitions,
            tuple(row["row_key"] for row in snapshots),
            tuple(row["row_key"] for row in events),
            tuple(source["sha256"] for source in sources),
            str(evidence),
        )

        def calculate():
            """同一核验流程生成账户投影；原始观测仅供当前复盘请求。"""
            return account_performance(
                instance,
                snapshots,
                execution_events(instance, events),
                published["revision"],
                session,
                True,
                through=cutoff,
                cash_flow_verification=evidence,
                statement_fills=fills,
                return_periods=return_periods,
                expected_day=expected_day,
                include_observation_points=include_observation_points,
            )

        # 逐笔观测只在本次请求生成，只有共享结果需要防止调用方改写。
        actual = (
            calculate()
            if include_observation_points
            else deepcopy(self._history.result(key, calculate))
        )
        actual["revision"] = published["revision"]
        if not include_allocations:
            actual.pop("allocations")
        estimated = None
        actual["estimated"] = estimated
        from qrs.deployment.observation.deployment_performance import display_basis

        actual["display_basis"] = display_basis(actual, estimated)
        return actual

    def returns_summary(self, instance, published):
        """目录从同代端点与已选原件计算收益，保持零历史分区扫描。"""
        from qrs.brokers.accounts.returns import account_return_path
        from qrs.deployment.observation.statement_sources import performance_facts

        through = datetime.fromisoformat(published["generated_at"])
        sources = [
            s
            for s in published.get("statement_sources", [])
            if datetime.fromisoformat(s["received_at"]) <= through
        ]
        periods, _ = performance_facts(self.settings, instance, sources)
        account = published["account_summary"]
        points = [
            dict(at=instance.baseline_at.isoformat(), equity=account["initial_equity"]),
            dict(at=account["as_of"], equity=account["equity"]),
        ]
        result = account_return_path(
            points,
            periods,
            instance.baseline_at,
            instance.currency,
            through,
            instance.cash_flow_coverage == "verified_no_external_flows",
        )
        result.pop("by_at")
        result["return_session_date"] = (
            session_date(result["return_as_of"], instance.calendar, instance.timezone)
            if result["return_as_of"]
            else None
        )
        return result

    def cash_flow_verification(
        self,
        instance: Deployment,
        published: dict[str, Any],
        end: datetime,
        known_at: datetime,
    ) -> dict[str, Any] | None:
        """目录与完整绩效共用同代官方核验；只读取截止时刻已接收的原件。"""
        from qrs.deployment.observation.statement_sources import period_cash_evidence

        sources = [
            source
            for source in published.get("statement_sources", [])
            if datetime.fromisoformat(source["received_at"]) <= known_at
        ]
        return period_cash_evidence(self.settings, instance, sources, end)

    def allocations(
        self, deployment_id: str, revision: int | None = None
    ) -> dict[str, Any]:
        """仓位历史独立按需读取，首屏绩效查询不携带逐股票权重。"""
        state = self.status(deployment_id)
        published = self.published(
            deployment_id, revision if revision is not None else state["revision"]
        )
        token = (
            state["data_revision"]
            if published["revision"] == state["revision"]
            else str(published["revision"])
        )
        performance = self._history.result(
            ("performance-view-base", deployment_id, token),
            lambda: self._performance(
                deployment_id, published, include_allocations=True
            ),
        )
        return {
            "deployment_id": deployment_id,
            "revision": performance["revision"],
            "rows": deepcopy(performance["allocations"]),
        }

    def diagnostics(
        self, deployment_id: str, view: str, revision: int | None = None
    ) -> dict[str, Any]:
        """只从同一发布代生成回测共用诊断，数据不足的能力保留具体原因。"""
        from qrs.deployment.observation.deployment_diagnostics import (
            instance_diagnostics,
        )

        published = self.published(deployment_id, revision)
        instance = self.registry.get(deployment_id)
        run_id = (
            max(published["bindings"], key=lambda row: row["created_at"])["run_id"]
            if published["bindings"]
            else None
        )
        if view in {"trade-performance", "trades"}:
            return instance_diagnostics(
                deployment_id,
                view,
                [],
                {},
                instance.timezone,
                run_id,
                instance.calendar,
            )
        performance = self._performance(
            deployment_id, published, include_allocations=False, include_estimate=False
        )
        return instance_diagnostics(
            deployment_id,
            view,
            self._unique_snapshots(deployment_id, published),
            performance,
            instance.timezone,
            run_id,
            instance.calendar,
        )

    def benchmarks(self, deployment_id: str) -> list[dict[str, Any]]:
        """复用正式基准库查询，基准首日收盘口径与账户真实期初分别注明。"""
        instance = self.registry.bounded(deployment_id)
        published = self.published(deployment_id)
        start = session_date(
            instance.started_at.isoformat(), instance.calendar, instance.timezone
        )
        end = session_date(
            published["account_summary"]["as_of"], instance.calendar, instance.timezone
        )
        reader = self._benchmarks or self._benchmark_query.benchmark_overlays
        return reader(start, end)

    def candidates(
        self, deployment_id: str, revision: str | int | None = None
    ) -> dict[str, Any]:
        """展开候选区时读取同代候选与市场事实，首屏不携带候选明细。"""
        numeric = (
            int(revision) if revision is not None and str(revision).isdigit() else None
        )
        published = self.published(deployment_id, numeric)
        raw = published["execution_view"]
        return {
            "revision": published["revision"],
            "market": deepcopy(raw["strategy"].get("market")),
            "rows": deepcopy(raw["candidates"]),
        }

    def _notice(self, view, kind, event, details_url):
        """只从该部署发布的来源水位读取订单事件与决定前价格。"""
        from datetime import timedelta

        from qrs.deployment.observation.event_reports import build_notice
        from qrs.deployment.observation.observation_history import (
            read_history,
            read_indexed_prices,
        )
        from qrs.deployment.observation.order_price_chart import add_order_price_chart

        report = build_notice(view, kind, event, details_url)
        if kind != "event" or not event or not event.get("order_context"):
            return report
        context = event["order_context"]
        intent = context["intent"]
        run_id = intent["run_id"]
        event_run_id = event.get("source_run_id", run_id)
        watermarks = view.source_watermarks
        if (
            not 0
            < context["source_sequence"]
            <= watermarks.get(run_id, {}).get("sequence", 0)
        ):
            raise ValueError("订单价格水位超出部署已发布事实")
        if (event["kind"] == "intent_result" and event_run_id != run_id) or not (
            0
            < event["source_sequence"]
            <= watermarks.get(event_run_id, {}).get("sequence", 0)
        ):
            raise ValueError("订单回报超出部署已发布事实")
        cutoff = datetime.fromisoformat(intent["decision_at"])
        start = cutoff - timedelta(minutes=90)
        sessions = {
            session_date(at.isoformat(), view.calendar, view.timezone)
            for at in (start, cutoff)
        }
        rows = []
        directory = self.settings.storage_root / "deployment_views" / view.deployment_id
        for session in sorted(sessions):
            path = directory / "history" / session / "prices.parquet"
            if not path.exists():
                continue
            selected = read_indexed_prices(path, intent["instrument_id"])
            if selected is None:
                selected = [
                    row
                    for row in read_history(path)
                    if row.get("instrument_id") == intent["instrument_id"]
                ]
            rows.extend(row for row in selected if row.get("source_run_id") == run_id)
        return add_order_price_chart(report, event, rows, view.timezone)

    def report(
        self,
        deployment_id: str,
        kind: str,
        session: str | None = None,
        event: dict[str, Any] | None = None,
        details_url: str | None = None,
        view: ObservationView | None = None,
    ) -> AccountReport:
        """周期报告共享完整账户结果，即时事件只展示本次动作与实际时点。"""
        from qrs.deployment.observation.deployment_reports import (
            instance_report,
            report_session_bounds,
        )

        view = view or self.view(deployment_id, include_report=False)
        if kind in {"event", "health"}:
            return self._notice(view, kind, event, details_url)
        view = view.model_copy(deep=True)
        cutoff = None
        missing_context = False
        if event is not None:
            cutoff = datetime.fromisoformat(
                event.get("decision_at")
                or event.get("broker_at")
                or event.get("at")
                or event["recorded_at"]
            )
        elif session is not None:
            from datetime import timedelta

            opened, closed = report_session_bounds(view, session)
            cutoff = (
                opened
                if kind == "premarket"
                else closed + timedelta(minutes=20)
                if kind == "close"
                else performance_session_cutoff(
                    self.registry.get(deployment_id), session
                )
            )
        published_at = datetime.fromisoformat(view.generated_at)
        if cutoff is not None:
            cutoff = min(cutoff, published_at)
            published = self.published(deployment_id, view.source_sequence)
            available = unique_account_snapshots(
                [
                    row
                    for row in self._rows(deployment_id, "snapshots", published)
                    if snapshot_available(row, cutoff)
                    and (
                        session is None
                        or session_date(row["at"], view.calendar, view.timezone)
                        <= session
                    )
                ]
            )
            if not available:
                raise ValueError("报告截止时刻之前没有账户事实")
            estimates = view.account.get("cash_activity_estimates", [])
            view.account = dict(available[-1]["account"])
            view.account["cash_activity_estimates"] = [
                {
                    **row,
                    **(
                        {
                            "status": "pending_broker_verification",
                            "settled_by_batch_digest": None,
                            "verified_at": None,
                        }
                        if row.get("verified_at")
                        and datetime.fromisoformat(row["verified_at"]) > cutoff
                        else {}
                    ),
                }
                for row in estimates
                if datetime.fromisoformat(row["authorized_at"]) <= cutoff
            ]
            view.positions = available[-1]["positions"]
            view.as_of = available[-1]["at"]
            for field in ("market", "prepared"):
                context = view.strategy.get(field)
                market = (
                    context.get("market")
                    if context and field == "prepared"
                    else context
                )
                if market and datetime.fromisoformat(market["available_at"]) > cutoff:
                    view.strategy[field] = None
                    missing_context = True
                    if field == "market":
                        view.candidates = []
            runtime_at = view.health.get("runtime_updated_at")
            _cutoff_candidate_quotes(
                view.candidates,
                cutoff,
                bool(runtime_at and datetime.fromisoformat(runtime_at) <= cutoff),
            )
            prepared = view.strategy.get("prepared")
            if prepared is not None:
                _cutoff_candidate_quotes(prepared["candidates"], cutoff, False)
            view.decisions = [
                row for row in view.decisions if _event_available(row, cutoff)
            ]
        report = instance_report(
            view,
            self.performance(
                deployment_id,
                session,
                cutoff or published_at,
                view.source_sequence,
                include_allocations=False,
                include_estimated_allocations=False,
            ),
            kind,
            session,
            event,
            details_url,
        )
        if missing_context:
            report.completeness = "incomplete"
            report.summary += " 该报告时刻的策略背景未完整归档，后续版本未用于补写。"
        if kind == "close" and session:
            _, close = report_session_bounds(view, session)
            if view.as_of is None or datetime.fromisoformat(view.as_of) < close:
                report.completeness = "incomplete"
                report.summary += " 缺少收盘窗口账户快照，展示最后已保存事实。"
        if kind == "overview" and session is None and event is None:
            published = self.published(deployment_id, view.source_sequence)
            if (
                published.get("statement_sources")
                and view.observation_source != "statement"
            ):
                from qrs.deployment.observation.statement_reports import (
                    add_statement_history,
                )

                add_statement_history(
                    report,
                    self.settings,
                    self.registry.get(deployment_id),
                    published["statement_sources"],
                )
        from qrs.notifications.reports import refresh_report_identity

        return refresh_report_identity(report)

    def reports(self, deployment_id: str) -> list[dict[str, Any]]:
        """按长期归属列出已落盘报告，Run 变化不改变查询范围。"""
        from qrs.notifications.query.notifications import NotificationQuery

        self.registry.get(deployment_id)
        return [
            AccountReport.model_validate(row).model_dump(mode="json")
            for row in NotificationQuery(self.settings).reports(deployment_id)
        ]
