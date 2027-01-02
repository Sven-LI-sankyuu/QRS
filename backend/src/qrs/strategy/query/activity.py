"""在来源适配完成后汇总复盘事实；保留明确关联，先去重再筛选和分页。"""

import json
from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime

from qrs.strategy.query.activity_models import (
    ActivityDay,
    ActivityItem,
    ActivityPoint,
    ActivityResponse,
)


def review_symbol(value, symbols):
    """优先精确身份，仅在冻结范围唯一时消去已知路由包装。"""
    if not value or not symbols or value in symbols:
        return value
    raw = value.removesuffix(".SMART").removesuffix(".LOCAL")
    if raw.startswith(("BINANCE:spot:", "BINANCE:perpetual:")):
        raw = raw.split(":")[-1]
    return raw if raw in symbols else value


def recorded_metrics(diagnostic, instrument, columns=None):
    """按显式决策关联读取已保存的标准打分列，不计算新分数或新排名。"""
    if not diagnostic or not instrument:
        return {}
    result = {}

    def record(
        kind: str, value: float | None, legacy_name: str, factor: str | None = None
    ) -> None:
        """逐笔原文保留原标签，透视表以独立列身份和因子名关联。"""
        if columns is None:
            result[legacy_name] = value
            return
        key = json.dumps([kind, factor], ensure_ascii=False)
        columns[key] = dict(key=key, kind=kind, factor=factor)
        result[key] = value

    scores = diagnostic.get("scores_json")
    if isinstance(scores, str):
        values = json.loads(scores)
        if instrument in values:
            record("score", values[instrument], "score")
    if isinstance(diagnostic.get("selected_json"), str):
        record(
            "selected",
            int(instrument in json.loads(diagnostic["selected_json"])),
            "入选",
        )
    if isinstance(diagnostic.get("components_json"), str):
        for key, part in json.loads(diagnostic["components_json"]).items():
            record("budget", part["contract"]["budget"], f"预算 · {key}", key)
            if part["weights"] is not None:
                record(
                    "component", part["weights"][instrument], f"原始目标 · {key}", key
                )
                record(
                    "weighted",
                    part["contributions"][instrument],
                    f"预算贡献 · {key}",
                    key,
                )
                series = part["inputs"][instrument]
                record("first_price", series[0], f"窗口起价 · {key}", key)
                record("last_price", series[-1], f"窗口末价 · {key}", key)
    components = diagnostic.get("raw_components_json")
    if isinstance(components, str):
        for key, values in json.loads(components).items():
            if instrument in values:
                record("raw", values[instrument], key, key)
    for field, prefix in [
        ("rank_components_json", "排名"),
        ("contributions_json", "分数贡献"),
    ]:
        if isinstance(diagnostic.get(field), str):
            for key, values in json.loads(diagnostic[field]).items():
                if instrument in values:
                    record(
                        "rank" if field == "rank_components_json" else "contribution",
                        values[instrument],
                        f"{prefix} · {key}",
                        key,
                    )
    if isinstance(diagnostic.get("factor_weights_json"), str):
        for key, weight in json.loads(diagnostic["factor_weights_json"]).items():
            record("weight", weight, f"单因子权重 · {key}", key)
    if isinstance(diagnostic.get("target_json"), str):
        targets = json.loads(diagnostic["target_json"])["weights"]
        if instrument in targets:
            record("target", float(targets[instrument]), "目标仓位")
            record(
                "gross_target",
                sum(abs(float(v)) for v in targets.values()),
                "目标总敞口",
            )
    for field, kind, label in [
        ("positions_before_json", "position", "调仓前数量"),
        ("target_weights_json", "target", "目标仓位"),
        ("target_positions_json", "quantity", "目标数量"),
    ]:
        if isinstance(diagnostic.get(field), str):
            items = json.loads(diagnostic[field])
            if instrument in items:
                record(kind, items[instrument], label)
    return result


def _event_key(value):
    """绝对时刻按时间戳排序，服务器钟面按原始顺序值排序，不使用宿主时区。"""
    if not value:
        return float("-inf")
    at = datetime.fromisoformat(value)
    return at.timestamp() if at.tzinfo else (at - datetime(1970, 1, 1)).total_seconds()


def select_activity(
    rows, *, start=None, end=None, day=None, instrument_id=None, review_symbols=()
):
    """先核验全量事件身份和决策时序，再按窗口筛选并稳定排序。"""
    unique = {}
    for raw in rows:
        row = ActivityItem.model_validate(raw)
        row = row.model_copy(
            update={
                "status_label": {
                    "pending_effective": "待生效",
                    "open": "已受理待成交",
                    "partially_filled": "部分成交",
                    "filled": "全部成交",
                    "canceled": "已撤销",
                    "rejected": "券商拒单",
                    "blocked": "发送前中止",
                    "unconfirmed": "结果未确认",
                }.get(row.status, row.status),
                "action_label": {
                    "submit": "提交",
                    "replace": "同票修改",
                    "cancel": "撤销",
                }.get(row.action, row.action),
            }
        )
        if row.status and row.status_scope == "run_end":
            row = row.model_copy(
                update={
                    "status_label": "运行结束时 · " + (row.status_label or row.status)
                }
            )
        key = row.kind, row.event_id
        if key in unique and unique[key] != row:
            raise ValueError("同一复盘事件身份出现冲突")
        unique[key] = row
    decisions = {
        row.decision_id: row.decision
        for row in unique.values()
        if row.kind == "decision" and row.decision is not None
    }
    selected = []
    for row in unique.values():
        if row.decision_id in decisions:
            row = row.model_copy(update={"decision": decisions[row.decision_id]})
        if row.kind == "fill" and row.at and row.decision:
            delay = (
                datetime.fromisoformat(row.at) - row.decision.decision_at
            ).total_seconds()
            if delay < 0:
                raise ValueError("成交早于所关联的策略决策")
            row = row.model_copy(
                update={
                    "execution_delay_seconds": delay,
                    "reference_price_offset": row.price - row.decision.reference_price
                    if row.price is not None
                    and row.decision.reference_price is not None
                    else None,
                }
            )
        if (
            (start is None or row.session_date >= start)
            and (end is None or row.session_date <= end)
            and (day is None or row.session_date == day)
            and (
                instrument_id is None
                or review_symbol(row.instrument_id, review_symbols) == instrument_id
            )
        ):
            selected.append(row)
    selected.sort(
        key=lambda row: (
            row.session_date,
            _event_key(row.at),
            row.kind,
            row.event_id,
        )
    )

    return selected, unique, decisions


def activity_response(
    source_id,
    revision,
    scope,
    evidence,
    rows,
    *,
    start=None,
    end=None,
    day=None,
    instrument_id=None,
    review_symbols=(),
    cursor=0,
    limit=100,
    detail=False,
    fills_only=False,
    observations=None,
    diagnostics=None,
):
    """窗口计数仅含期内事件，引用的原决策允许位于窗口之外。"""
    if cursor < 0 or not 1 <= limit <= 500:
        raise ValueError("复盘分页超出范围")
    for value in (start, end, day):
        if value:
            date.fromisoformat(value)
    if start and end and start > end:
        raise ValueError("复盘起始日不能晚于结束日")
    selected, unique, decisions = select_activity(
        rows,
        start=start,
        end=end,
        day=day,
        instrument_id=instrument_id,
        review_symbols=review_symbols,
    )

    def account_marker(items):
        """汇总账户中有明确方向的成交。委托、决策和未知方向不推断买卖。"""
        sides = {row.side for row in items if row.kind == "fill"}
        if "buy" in sides and "sell" in sides:
            return "both"
        if "buy" in sides:
            return "buy"
        if "sell" in sides:
            return "sell"
        return None

    grouped = defaultdict(list)
    for row in selected:
        grouped[row.session_date].append(row)
    days = []

    def count_or_unknown(count, capability):
        """来源没有完整覆盖时，零条已知记录保持未知。"""
        return (
            count
            if count or evidence.get(capability, {}).get("state") == "complete"
            else None
        )

    for session, items in sorted(grouped.items()):
        strategy = [row for row in items if row.scope == "strategy"]
        fills = [row for row in strategy if row.kind == "fill"]
        preview = sorted(
            strategy, key=lambda row: (row.kind != "fill", row.kind != "decision")
        )[:3]
        days.append(
            ActivityDay(
                session_date=session,
                account_marker=account_marker(items),
                decision_count=count_or_unknown(
                    sum(row.kind == "decision" for row in strategy), "decisions"
                ),
                order_count=count_or_unknown(
                    sum(row.kind == "order" for row in strategy), "orders"
                ),
                fill_count=count_or_unknown(len(fills), "fills"),
                buy_count=sum(row.side == "buy" for row in fills),
                sell_count=sum(row.side == "sell" for row in fills),
                closed_trade_count=sum(row.kind == "closed_trade" for row in strategy),
                account_fill_count=sum(
                    row.kind == "fill" and row.scope == "account" for row in items
                ),
                portfolio_marker_count=sum(
                    row.kind == "decision"
                    and row.decision is not None
                    and row.decision.purpose is not None
                    for row in strategy
                ),
                preview=preview,
            )
        )
    points = []
    if observations:
        timeline = sorted(
            observations,
            key=lambda point: datetime.fromisoformat(point["date"]).timestamp(),
        )
        stamps = [
            datetime.fromisoformat(point["date"]).timestamp() for point in timeline
        ]
        buckets = defaultdict(list)
        for row in selected:
            if row.at is None:
                continue
            index = bisect_left(stamps, datetime.fromisoformat(row.at).timestamp())
            if (
                index < len(timeline)
                and timeline[index]["value"] is not None
                and (
                    index > 0 or datetime.fromisoformat(row.at).timestamp() == stamps[0]
                )
            ):
                buckets[index].append(row)
        for index, items in sorted(buckets.items()):
            value = activity_response(source_id, revision, scope, evidence, items)
            # 一个真实区间可以跨交易日，计数合并，明细仍各守原交易日。
            counts = {
                key: sum((getattr(day, key) or 0) for day in value.days)
                for key in (
                    "decision_count",
                    "order_count",
                    "fill_count",
                    "buy_count",
                    "sell_count",
                    "closed_trade_count",
                    "account_fill_count",
                    "portfolio_marker_count",
                )
            }
            for key, capability in (
                ("decision_count", "decisions"),
                ("order_count", "orders"),
                ("fill_count", "fills"),
            ):
                counts[key] = count_or_unknown(counts[key], capability)
            points.append(
                ActivityPoint(
                    date=timeline[index]["date"],
                    account_marker=account_marker(items),
                    session_date=items[-1].session_date,
                    preview=[item for day in value.days for item in day.preview][:3],
                    **counts,
                )
            )
    detail_rows = (
        [row for row in selected if row.kind == "fill"] if fills_only else selected
    )
    page = detail_rows[cursor : cursor + limit] if detail else []
    scorecards = []
    if diagnostics and detail:
        relevant = dict.fromkeys(r.decision_id for r in page if r.decision_id)
        if day and cursor == 0:
            relevant.update(
                dict.fromkeys(r.decision_id for r in selected if r.kind == "decision")
            )
        linked = defaultdict(lambda: defaultdict(list))
        for fill in unique.values():
            if (
                fill.kind == "fill"
                and fill.scope == "strategy"
                and fill.decision_id in relevant
            ):
                linked[fill.decision_id][fill.instrument_id].append(fill)
        for key in relevant:
            snapshot = diagnostics.get(key, {})
            source = snapshot.get("scores_json")
            if not isinstance(source, str) and isinstance(
                snapshot.get("components_json"), str
            ):
                source = snapshot.get("target_weights_json")
            if key not in decisions or not isinstance(source, str):
                continue
            symbols = json.loads(source)
            if not isinstance(symbols, dict) or not symbols:
                continue
            columns = {}
            cards = {}
            fills = {}
            for symbol in symbols:
                name = (
                    symbol
                    if symbol in linked[key]
                    else symbol.removesuffix(".SMART").removesuffix(".LOCAL")
                )
                cards[symbol] = recorded_metrics(snapshot, symbol, columns)
                fills[symbol] = linked[key].get(name, [])
            scorecards.append(
                dict(
                    decision_id=key,
                    decision_at=decisions[key].decision_at.isoformat(),
                    columns=list(columns.values()),
                    scores=cards,
                    fills=fills,
                )
            )
    return ActivityResponse(
        source_id=source_id,
        revision=str(revision),
        scope=scope,
        evidence=evidence,
        days=days,
        points=points,
        items=page,
        scorecards=scorecards,
        total=len(detail_rows),
        next_cursor=cursor + limit
        if detail and cursor + limit < len(detail_rows)
        else None,
    )
