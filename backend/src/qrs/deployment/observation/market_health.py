"""把同一部署行情事实投影给状态查询、巡检和只读接续核对。"""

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
    requests = {r["instrument_id"]: r for r in row["requests"] if r["kind"] == "quote"}
    valid = {
        k
        for k in row["valid"]
        if k in requests
        and requests[k]["health"]["state"] == "live"
        and requests[k]["health"]["last_valid_at"]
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
            for r in requests.values()
            if r["health"].get("reason")
            and r["health"]["reason"].removeprefix("ibkr_").isdigit()
        }
    )
    quiet = not in_session
    late = now > opened + timedelta(seconds=68) and (
        not minute
        or (now - datetime.fromisoformat(minute["ended_at"])).total_seconds() > 68
    )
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
        if (
            late
            or missing
            or row["history"]
            or (minute and len(expected) < len(row["continuous"]))
        ):
            report(
                "market_minutes", "连续分钟存在缺口", set(missing) | set(row["history"])
            )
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
    return dict(
        active=in_session,
        ok=not issues,
        issues=issues,
        connection=row["connection"],
        valid=sorted(valid),
        covered=sorted(set(expected) - set(missing) - set(row["history"])),
        extension=dict(
            key="market_health",
            title="部署行情",
            fields=[dict(key=k, label=label, value=v) for k, label, v in fields],
        ),
    )
