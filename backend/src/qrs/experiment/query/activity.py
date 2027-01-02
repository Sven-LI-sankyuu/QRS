"""只读复盘本次运行；原生逐笔与外部闭仓表按来源合同分别投影。"""

import json
from bisect import bisect_left, bisect_right
from datetime import date
from functools import lru_cache, partial

import pandas as pd

from qrs.data.instruments.calendar import session_date
from qrs.experiment.artifacts.lifecycle import artifact_state, core_available
from qrs.experiment.backtest.contracts import vnpy_order_side
from qrs.io import read_json, read_yaml, sha256_file
from qrs.strategy.decisions import DecisionRecord
from qrs.strategy.query.activity import (
    activity_response,
    recorded_metrics,
    select_activity,
)
from qrs.strategy.query.activity_models import ActivityResponse


def run_activity(query, run_id, **filters):
    """从核验后的运行事实构建窗口汇总及分页明细。"""
    source = _activity_source(
        query,
        run_id,
        detail=filters.get("detail"),
        start=filters.get("day") or filters.get("start"),
        end=filters.get("day") or filters.get("end"),
        fills_only=filters.get("fills_only", False),
    )
    return activity_response(**source, **filters)


def price_activity(query, run_id):
    """一个行情请求只解码一次运行原件。不同标的和分页共用同一份已核对成交。"""

    @lru_cache(maxsize=1)
    def snapshot():
        """保留全量去重、决策关联和成交时序校验，省去图上不用的诊断和日汇总。"""
        source = _activity_source(query, run_id, detail=False)
        selected, _, _ = select_activity(source["rows"])
        fills = [row for row in selected if row.kind == "fill"]
        return (
            [row.session_date for row in fills],
            fills,
            source["scope"],
            source["evidence"],
        )

    def read(*, start, end, detail, fills_only, cursor, limit):
        """从各自的交易日窗口分页。标的路由和每条走势的笔数上限由调用方统一处理。"""
        if not detail or not fills_only or cursor < 0 or not 1 <= limit <= 500:
            raise ValueError("行情标记只支持逐笔成交分页")
        date.fromisoformat(start)
        date.fromisoformat(end)
        if start > end:
            raise ValueError("复盘起始日不能晚于结束日")
        dates, fills, scope, evidence = snapshot()
        left, right = bisect_left(dates, start), bisect_right(dates, end)
        return ActivityResponse(
            source_id=run_id,
            revision=run_id,
            scope=scope,
            evidence=evidence,
            days=[],
            items=fills[left + cursor : min(left + cursor + limit, right)],
            total=right - left,
            next_cursor=cursor + limit if cursor + limit < right - left else None,
        )

    return read


def _activity_source(query, run_id, *, detail, start=None, end=None, fills_only=False):
    """逐类核验清单摘要；解释损坏仍保留已核实的成交。"""
    root = query.registry.get_run_path(run_id)
    manifest = read_json(root / "manifest.json")
    if manifest["run_id"] != run_id:
        raise ValueError("复盘清单运行身份不符")
    entries = {entry["path"]: entry for entry in manifest["files"]}
    if len(entries) != len(manifest["files"]):
        raise ValueError("复盘清单包含重复工件")
    state = artifact_state(root)
    evidence = {}

    def table(name, capability):
        """区分未记录、明示归档、意外丢失和正文损坏。"""
        entry = entries.get(name)
        deferred = set(state.get("deferred_artifacts", [])) | {
            item["path"] for item in state.get("removed_files", [])
        }
        path = root / name
        if entry is None and name not in deferred:
            evidence[capability] = dict(
                state="not_recorded", reason="本次运行未记录该类事实"
            )
            return []
        if not path.is_file():
            archived = name in deferred or (
                state.get("state") != "hot" and not core_available(state)
            )
            evidence[capability] = dict(
                state="archived" if archived else "corrupt",
                reason="工件已归档" if archived else f"已登记工件意外缺失: {name}",
            )
            return []
        if (
            entry is None
            or path.stat().st_size != entry["bytes"]
            or sha256_file(path) != entry["sha256"]
        ):
            evidence[capability] = dict(
                state="corrupt", reason=f"工件摘要校验失败: {name}"
            )
            return []
        try:
            frame = pd.read_parquet(path)
            required = {
                "trades.parquet": {
                    "trade_id",
                    "order_id",
                    "datetime",
                    "vt_symbol",
                    "direction",
                    "price",
                    "volume",
                },
                "orders.parquet": {
                    "order_id",
                    "datetime",
                    "vt_symbol",
                    "direction",
                    "price",
                    "volume",
                    "status",
                },
                "closed-trades.parquet": {
                    "outcome_id",
                    "vt_symbol",
                    "volume",
                    "exit_at",
                    "exit_price",
                },
            }.get(name, set())
            if required - set(frame.columns):
                raise ValueError(
                    f"{name} 缺少来源合同列: {sorted(required - set(frame.columns))}"
                )
            values = json.loads(frame.to_json(orient="records", date_format="iso"))
            if native and capability in {"orders", "fills"}:
                for row in values:
                    row["side"] = vnpy_order_side(row["direction"])
        except (ValueError, OSError) as error:
            evidence[capability] = dict(state="corrupt", reason=str(error))
            return []
        evidence[capability] = dict(state="complete", reason=None)
        return values

    facts_entry = entries.get("backtest-facts.json")
    facts_path = root / "backtest-facts.json"
    if facts_entry is None or not facts_path.is_file():
        archived = state.get("state") != "hot" and not core_available(state)
        status = (
            "unavailable"
            if facts_entry is None
            else "archived"
            if archived
            else "corrupt"
        )
        reason = (
            "运行没有声明逐笔来源"
            if facts_entry is None
            else "来源事实已归档"
            if archived
            else "已登记的来源事实意外缺失"
        )
        return dict(
            source_id=run_id,
            revision=run_id,
            scope="unknown",
            evidence={
                key: dict(state=status, reason=reason)
                for key in ("fills", "orders", "decisions", "closed_trades")
            },
            rows=[],
        )
    if sha256_file(facts_path) != facts_entry["sha256"]:
        raise ValueError("回测来源事实摘要校验失败")
    facts = read_json(facts_path)
    if facts["run_id"] != run_id or facts["schema_version"] != "1":
        raise ValueError("回测来源事实身份或版本不符")
    meta = facts.get("activity")
    native = bool(meta and meta.get("fills") == "vnpy_execution") or (
        meta is None and facts["catalog_benchmarks"] is True
    )
    calendar = (meta or {}).get("calendar", "XNYS")
    timezone = (meta or {}).get("timezone", "America/New_York")
    scope = (meta or {}).get("scope", "unknown")
    native_frequency = None
    if native and "run.yaml" in entries:
        run_path = root / "run.yaml"
        if (
            not run_path.is_file()
            or sha256_file(run_path) != entries["run.yaml"]["sha256"]
        ):
            raise ValueError("冻结运行范围校验失败")
        data = read_yaml(run_path)["resolved_config"]["data"]
        native_frequency = data.get("frequency")
        symbols = data.get("symbols")
        if meta is None and symbols:
            scope = "single" if len(symbols) == 1 else "portfolio"
    rows = []
    decisions = table("decisions.parquet", "decisions")
    for raw in decisions:
        try:
            raw["context_metrics"] = json.loads(raw.pop("context_metrics_json"))
            raw["indicators"] = json.loads(raw.pop("indicators_json", "[]"))
            record = DecisionRecord.model_validate(raw)
        except (ValueError, KeyError, TypeError) as error:
            evidence["decisions"] = dict(
                state="corrupt", reason=f"决策记录校验失败: {error}"
            )
            continue
        rows.append(
            dict(
                event_id=record.decision_id,
                kind="decision",
                at=record.decision_at.isoformat(),
                session_date=record.session_date.isoformat(),
                instrument_id=record.instrument_id,
                decision_id=record.decision_id,
                decision=record,
            )
        )
    if native:
        orders = table("orders.parquet", "orders")
        links = {row["order_id"]: row.get("decision_id") for row in orders}
        statuses = {
            "submitting": "open",
            "nottraded": "open",
            "parttraded": "partially_filled",
            "alltraded": "filled",
            "cancelled": "canceled",
            "rejected": "rejected",
            "提交中": "open",
            "未成交": "open",
            "部分成交": "partially_filled",
            "全部成交": "filled",
            "已撤销": "canceled",
            "拒单": "rejected",
        }
        for capability, name, kind, identity in (
            ("fills", "trades.parquet", "fill", "trade_id"),
            ("orders", "orders.parquet", "order", "order_id"),
        ):
            values = table(name, capability) if kind == "fill" else orders
            for raw in values:
                at = raw["datetime"]
                side = raw["side"]
                rows.append(
                    dict(
                        event_id=raw[identity],
                        kind=kind,
                        at=at,
                        session_date=session_date(at, calendar, timezone),
                        instrument_id=raw["vt_symbol"],
                        side=side,
                        position_effect=("平空" if side == "buy" else "平多")
                        if str(raw.get("offset", "")).lower() in {"close", "平"}
                        else ("开多" if side == "buy" else "开空")
                        if str(raw.get("offset", "")).lower() in {"open", "开"}
                        else None,
                        quantity=raw["volume"],
                        price=raw["price"],
                        order_id=raw["order_id"],
                        decision_id=raw.get("decision_id")
                        or links.get(raw["order_id"]),
                        status=statuses[raw["status"].lower().replace(" ", "")]
                        if raw.get("status")
                        else None,
                        status_scope="run_end" if kind == "order" else None,
                        processing_reason=raw.get("processing_reason"),
                        execution_bar_open_at=raw.get("execution_bar_open_at"),
                        execution_bar_close_at=raw.get("execution_bar_close_at"),
                        time_precision=raw.get("time_precision")
                        or (
                            "bar"
                            if native_frequency == "1d" and kind == "fill"
                            else None
                        ),
                    )
                )
        evidence["closed_trades"] = dict(
            state="unavailable", reason="逐笔成交为本次复盘口径"
        )
    else:
        evidence["fills"] = dict(
            state="unavailable", reason="该来源仅验收开平配对，未验收独立逐笔成交"
        )
        evidence["orders"] = dict(
            state="unavailable", reason="该来源未验收逐笔委托关联"
        )
        mt5 = (facts.get("engine") or {}).get("engine_id") == "mt5"
        if mt5:
            from qrs.experiment.query.market_review import verified_run_file
            from qrs.experiment.query.mt5_review import fills

            scope = "single"
            try:
                events = fills(partial(verified_run_file, query, run_id))
                if events is not None:

                    def session(event):
                        return event["session_date"]

                    left = bisect_left(events, start, key=session) if start else 0
                    right = (
                        bisect_right(events, end, key=session) if end else len(events)
                    )
                    rows.extend(e.copy() for e in events[left:right])
                    evidence["fills"] = dict(state="complete", reason=None)
            except (ValueError, OSError) as error:
                evidence["fills"] = dict(state="corrupt", reason=str(error))
        closed = (
            []
            if mt5 and fills_only
            else table("closed-trades.parquet", "closed_trades")
        )
        for raw in closed:
            at = pd.Timestamp(raw["exit_at"])
            # 未知服务器时区保留钟面日期，不能转换成精确时刻。
            day = (
                at.date().isoformat()
                if at.tzinfo is None
                else session_date(at.isoformat(), calendar, timezone)
            )
            rows.append(
                dict(
                    event_id=str(raw["outcome_id"]),
                    kind="closed_trade",
                    at=at.isoformat() if at.tzinfo is not None else None,
                    session_date=day,
                    instrument_id=raw["vt_symbol"],
                    quantity=raw["volume"],
                    price=raw["exit_price"],
                )
            )
    by_id = {}
    equity = facts.get("equity", [])
    if detail and "optimizer_diagnostics.parquet" in entries:
        diagnostics = table("optimizer_diagnostics.parquet", "diagnostics")
        by_id = {
            row["decision_id"]: row for row in diagnostics if row.get("decision_id")
        }
        for row in rows:
            row["recorded_metrics"] = recorded_metrics(
                by_id.get(row.get("decision_id")), row.get("instrument_id")
            )
    observations = None
    if equity and (facts.get("account") or {}).get("curve_basis") != "daily_equity":
        if all(
            len(str(point["date"])) > 10
            and pd.Timestamp(point["date"]).tzinfo is not None
            for point in equity
        ):
            observations = [
                dict(date=point["date"], value=point.get("balance")) for point in equity
            ]
    return dict(
        source_id=run_id,
        revision=run_id,
        scope=scope,
        evidence=evidence,
        rows=rows,
        observations=observations,
        diagnostics=by_id,
    )
