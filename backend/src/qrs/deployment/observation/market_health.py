"""把同一部署行情事实投影给状态查询、巡检和只读接续核对。"""

from collections import Counter
from datetime import datetime, timedelta


def market_status(row, now):
    """只在应有行情的时段检查时效，返回不含账户和底层异常文本的摘要。"""
    opened = datetime.fromisoformat(row["session_open"])
    closed = datetime.fromisoformat(row["session_close"])
    at = datetime.fromisoformat(row["at"])
    in_session = opened <= now < closed
    recent = timedelta(0) <= now - at <= timedelta(seconds=10)
    minute = row["minute"] or {}
    required = set(row["required"]) | set(row["unserved"])
    quotes = [r for r in row["requests"] if r["kind"] == "quote"]
    counts = Counter(r["instrument_id"] for r in quotes)
    requests = {r["instrument_id"]: r for r in quotes}
    valid = {
        k
        for k in row["valid"]
        if counts[k] == 1
        and requests[k]["health"]["state"] == "live"
        and requests[k]["health"]["last_valid_at"]
        and (
            not requests[k].get("sent_at")
            or datetime.fromisoformat(requests[k]["sent_at"])
            <= datetime.fromisoformat(requests[k]["health"]["last_valid_at"])
        )
        and 0
        <= (
            now - datetime.fromisoformat(requests[k]["health"]["last_valid_at"])
        ).total_seconds()
        <= 10
    }
    absent = sorted(required - valid)
    expected = minute.get("expected", [])
    missing = minute.get("missing", [])
    errors = sorted(
        {
            r["health"]["reason"]
            for r in quotes
            if r["health"].get("reason")
            and r["health"]["reason"].removeprefix("ibkr_").isdigit()
        }
    )
    quiet = not in_session
    minute_at = datetime.fromisoformat(minute["ended_at"]) if minute else None
    late = (not minute and now > opened + timedelta(seconds=68)) or bool(
        minute_at
        and (not opened <= minute_at <= now or (now - minute_at).total_seconds() > 68)
    )
    uncovered = set(row["continuous"]) - set(expected) if minute else set()
    uncovered.update(minute.get("not_subscribed", []))
    uncovered.update(minute.get("partial_start", []))
    uncovered.update(
        set(row["continuous"]) - set(row.get("effective_continuous", row["continuous"]))
    )
    if late:
        uncovered.update(row["continuous"])
    if "received" in minute:
        uncovered.update(set(expected) - set(minute["received"]))
    issues = []

    def report(code, message, affected):
        """同一流的所有受影响标的共用一条巡检事故。"""
        issues.append(
            dict(
                source="market",
                code=code,
                message=message,
                severity="warning",
                observed_at=row["at"],
                affected=sorted(affected),
                errors=errors,
            )
        )

    if not quiet:
        if not recent:
            report("market_stale", "行情核验已超时", required)
        if absent or row["overload"]:
            report("market_quotes", "关键双边报价缺失 " + ", ".join(absent), absent)
        if late or missing or row["history"] or uncovered:
            report(
                "market_minutes",
                "连续分钟存在缺口",
                set(missing) | set(row["history"]) | uncovered,
            )
    checks = row.get("funding_checks", [])
    blocked = {
        v["symbol"]
        for v in checks
        if v["reason"]
        not in {"direct", "zero_size", "bid_at_or_below_stop", "release_closed"}
    }
    if blocked and in_session and recent:
        report("market_funding", "支付条件待核实", blocked)
    fields = [
        ("required", "关键报价有效数", f"{len(required & valid)} / {len(required)}"),
        ("sent", "已发 / 分配", f"{len(row['sent'])} / {len(row['allocated'])}"),
        (
            "minute",
            "分钟实到 / 应到",
            f"{len(expected) - len(missing)} / {len(expected)}",
        ),
        ("history", "补数中", len(row["history"])),
        ("coverage", "有效观测 / 尝试", f"{row['observed']} / {row['attempted']}"),
        ("displaced", "待补巡查", len(row["displaced"])),
        ("conditions", "观察条件", len(row["conditions"])),
        ("errors", "行情错误码", ", ".join(errors) or "—"),
        ("updated", "行情核验时间", row["at"]),
    ]
    if "targets" in minute:
        fields.extend(
            [
                (
                    "minute_targets",
                    "起点有效 / 目标",
                    f"{len(minute['active'])} / {len(minute['targets'])}",
                ),
                ("minute_unserved", "未订阅", len(minute["not_subscribed"])),
                ("minute_partial", "未满整分钟", len(minute["partial_start"])),
                ("minute_timeout", "截止缺报", len(minute["timed_out"])),
            ]
        )
    if "queue_age_seconds" in row:
        fields.append(
            ("queue", "最早排队时长（毫秒）", round(row["queue_age_seconds"] * 1000, 1))
        )
    if "funding_checks" in row:
        fields.extend(
            [
                (
                    "payment",
                    "可直接支付 / 本轮触价",
                    f"{sum(v['reason'] == 'direct' for v in checks)} / {len(checks)}",
                ),
                ("funding", "支付条件待核实", len(blocked)),
                (
                    "bid_stop",
                    "买一触及止损",
                    sum(v["reason"] == "bid_at_or_below_stop" for v in checks),
                ),
                (
                    "zero_size",
                    "风险限额下为零股",
                    sum(v["reason"] == "zero_size" for v in checks),
                ),
            ]
        )
    return dict(
        active=in_session,
        recent=recent,
        session_open=row["session_open"],
        ok=not issues,
        issues=issues,
        connection=row["connection"],
        valid=sorted(valid),
        funding_valid=sorted(
            {requests[key]["symbol"] for key in valid if requests[key].get("symbol")}
        ),
        covered=sorted(set(expected) - set(missing) - set(row["history"]) - uncovered),
        extension=dict(
            key="market_health",
            title="部署行情",
            fields=[dict(key=k, label=label, value=v) for k, label, v in fields],
        ),
    )


def quote_sample(row, now, key, *, max_age):
    """按实际请求、连接、接收时刻核对指定报价，不能用进程心跳代替双边报价。"""
    requests = [
        v for v in row["requests"] if v["instrument_id"] == key and v["kind"] == "quote"
    ]
    if len(requests) != 1:
        return "request_missing" if not requests else "request_conflict"
    q = requests[0]
    h = q["health"]
    stamp = h.get("last_valid_at")
    if h["state"] != "live" or not stamp:
        return h.get("reason") or h["state"]
    received = datetime.fromisoformat(stamp)
    if (
        received < datetime.fromisoformat(q["sent_at"])
        or not 0 <= (now - received).total_seconds() <= max_age
    ):
        return "age_or_generation"
    if key not in row["valid"]:
        return "not_visible"
    return "available"


def _intervals(rows, key, begin, now, max_age):
    """两次同代观测之间仅统计到旧报价失效。未知区间不计为有效或已证实停更。"""
    previous = None
    last = begin
    available = blind = known_missing = 0.0
    first = []
    periods = {}
    for row in rows:
        at = datetime.fromisoformat(row["at"])
        matches = [
            q
            for q in row["requests"]
            if q["instrument_id"] == key and q["kind"] == "quote"
        ]
        request = matches[0] if len(matches) == 1 else None
        identity = None
        if request is not None and request.get("request") is not None:
            identity = (request["request"], request["sent_at"])
        reason = quote_sample(row, at, key, max_age=max_age)
        if identity and reason == "available" and identity not in periods:
            periods[identity] = at
            first.append((at - datetime.fromisoformat(identity[1])).total_seconds())
        if identity and previous and previous[0] == identity:
            _, left, old, until = previous
            start = max(begin, left)
            if reason == old == "available":
                end = min(at, until)
                if end > start:
                    available += (end - start).total_seconds()
                    blind = max(blind, (start - last).total_seconds())
                    last = end
            elif (
                reason == old
                and reason != "available"
                and (at - left).total_seconds() <= max_age
            ):
                known_missing += max(0, (at - start).total_seconds())
        until = at
        if reason == "available":
            until = datetime.fromisoformat(
                request["health"]["last_valid_at"]
            ) + timedelta(seconds=max_age)
        previous = identity, at, reason, until
    total = (now - begin).total_seconds()
    return dict(
        window_seconds=total,
        paired_valid_seconds=round(available, 6),
        paired_missing_seconds=round(known_missing, 6),
        unknown_seconds=round(max(0, total - available - known_missing), 6),
        longest_unverified_seconds=round(max(blind, (now - last).total_seconds()), 6),
        first_seen_seconds=first,
    )


def quote_coverage(rows, key, now, *, seconds, max_age):
    """从最近一条证据向前核验同一连接。首尾、最长间隔和不可用原因分别报告。"""
    if not rows or seconds <= 0 or max_age <= 0 or not rows[-1].get("connection"):
        raise ValueError("缺少可核验的连续行情证据")
    latest = rows[-1]
    current = []
    for row in reversed(rows):
        at = datetime.fromisoformat(row["at"])
        if (
            row["connection"] != latest["connection"]
            or row["session_open"] != latest["session_open"]
        ):
            break
        if at > now or (current and at >= current[-1][0]):
            raise ValueError("盘前行情时间倒退或超前")
        current.append((at, quote_sample(row, at, key, max_age=max_age)))
        if (now - at).total_seconds() >= seconds:
            break
    prices = [v for _, v in current]
    span = (now - current[-1][0]).total_seconds()
    max_gap = max(
        [(now - current[0][0]).total_seconds()]
        + [
            (a[0] - b[0]).total_seconds()
            for a, b in zip(current, current[1:], strict=False)
        ]
    )
    current_state = (
        quote_sample(latest, now, key, max_age=max_age)
        if (now - current[0][0]).total_seconds() <= max_age
        else "sample_stale"
    )
    return dict(
        **_intervals(
            rows[-len(current) :], key, now - timedelta(seconds=seconds), now, max_age
        ),
        samples=len(prices),
        available=prices.count("available"),
        current_quote=current_state,
        span_seconds=span,
        max_interval_seconds=max_gap,
        exclusions={k: prices.count(k) for k in sorted(set(prices) - {"available"})},
    )


def decision_coverage(events, instrument, *, max_interval):
    """按实际决策计数，记录每代首报、再失效和有明确资金依赖的条件，不外推未观察时段。"""
    requests = {}
    issues = Counter()
    blocked = set()
    needed = set()
    previous = None
    unavailable = None
    longest = 0.0
    visible = total = 0
    for item in events:
        at = datetime.fromisoformat(item["decision_at"])
        if previous is not None and at < previous:
            raise ValueError("决策记录时间倒退")
        health = item["features"]["market_health"]
        snap = health["decision_snapshot"]
        current = snap["items"].get(instrument, {})
        key = (snap["connection"], current.get("request"), current.get("sent_at"))
        reason = current.get("reason")
        usable = current.get("symbol") in item["quotes"] and reason is None
        if not all(key):
            usable = False
            reason = reason or "no_request"
        else:
            sample = requests.setdefault(key, dict(first=None, expired_again=False))
            if usable and sample["first"] is None:
                delay = (at - datetime.fromisoformat(key[2])).total_seconds()
                if delay < 0:
                    raise ValueError("决策早于请求时间")
                sample["first"] = delay
            if sample["first"] is not None and not usable:
                sample["expired_again"] = True
        total += 1
        if usable:
            visible += 1
            unavailable = None
        else:
            issues[reason or "not_visible"] += 1
            if unavailable is None or (at - previous).total_seconds() > max_interval:
                unavailable = at
            longest = max(longest, (at - unavailable).total_seconds())
        if instrument in health.get("funding_symbols", ()):
            for entry in health.get("funding_checks", ()):
                if entry.get("reason") in {
                    "funding_quote_missing",
                    "release_requested",
                }:
                    needed.add(entry["condition_id"])
                    if entry["reason"] == "funding_quote_missing":
                        blocked.add(entry["condition_id"])
        previous = at
    return dict(
        total=total,
        available=visible,
        exclusions=dict(issues),
        longest_observed_outage=longest,
        requests=len(requests),
        first_seconds=[r["first"] for r in requests.values() if r["first"] is not None],
        expired_again=sum(r["expired_again"] for r in requests.values()),
        dependent_conditions=len(needed),
        blocked_conditions=len(blocked),
    )


def pending_market_checks(previous, market):
    """展示当前会话仍在核验的事项。只读展示不生成事故或改变交易门禁。"""
    if not market.get("active"):
        return []
    active = {issue["code"] for issue in market["issues"]}
    checks = []
    for family, prior in previous.items():
        if not family.startswith("market:") or prior.get("state") in (
            "healthy",
            "suspecting",
        ):
            continue
        code = family.split(":")[1]
        if code in active:
            continue
        same = all(
            prior.get(k) == market.get(k)
            for k in ("release", "connection", "session_open")
        )
        recovering = same and prior.get("state") == "recovering" and market.get("ok")
        checks.append(
            dict(
                source="market",
                code=code,
                severity="warning",
                recovery_phase="recovering" if recovering else "unverified",
                message="当前行情正在核验连续恢复"
                if recovering
                else "当前行情覆盖待核对",
            )
        )
    return checks
