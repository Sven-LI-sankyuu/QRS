"""在原账户停单期间固定中断位置与唯一收尾任务，核实原票、控制链及独立接管边界。

盘前只读原账。收尾允许一笔事先指明的人工退出，所有成交与费用由原账户提供。
"""

import fcntl
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.brokers.contracts import BrokerStatementEntry
from qrs.brokers.risk.stop import control_chain
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.observation.broker_observation import account_database
from qrs.deployment.releases.releases import verify_release
from qrs.io import read_json, sha256_file
from qrs.storage.event_journal import EventJournal

from .protected_handoff import latest_snapshot, required, verify_stop
from .strategy_handoff import digest


class Closeout(BaseModel):
    """由原任务独占、签收时已有明确客户引用的一次模拟退出。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    release: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]+$")
    task_pid: int = Field(gt=0, strict=True)
    task_lock: Path
    task_receipt: Path
    task_program: Path
    close_receipt: Path
    client: str = Field(min_length=1)
    entry: str = Field(min_length=1)
    blocked: str = Field(min_length=1)
    quantity: int = Field(gt=0, strict=True)
    symbol: str = Field(min_length=1)
    market_client: int = Field(ge=1, lt=2**31, strict=True)
    input_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    takeover_before: AwareDatetime
    failure_reason: str = Field(min_length=1)
    reviewed_by: str = Field(min_length=1)


def journal(root, manifest):
    """限定原始登记和同一策略，决策缺口由原日志保留。"""
    folder = root / "journals" / manifest.release_id
    identity = JournalIdentity.model_validate(read_json(folder / "run.json"))
    required(
        (identity.deployment_id, identity.strategy_id, identity.release_id)
        == (manifest.deployment_id, manifest.strategy_id, manifest.release_id),
        "原日志身份与登记不符",
    )
    return EventJournal(identity, folder, readonly=True)


def task_identity(plan):
    """核对实际命令、启动代次和由原任务占用的独立锁，拒绝拿其他存活进程作证。"""
    from os import stat

    root = Path("/proc") / str(plan.task_pid)
    args = (root / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
    path = plan.task_program
    lock = plan.task_lock
    required(
        all(p.is_absolute() for p in (path, lock, plan.task_receipt))
        and path.is_file()
        and lock.is_file()
        and not plan.task_receipt.exists()
        and path.resolve()
        in {
            ((root / "cwd") / item).resolve()
            for item in args[1:]
            if item.endswith(".py")
        }
        and any(fd.resolve() == lock.resolve() for fd in (root / "fd").iterdir()),
        "原任务、运行文件、占用锁或领取记录不符",
    )
    with lock.open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise PermissionError("原任务未持有独占锁")
    return dict(
        program=sha256_file(path),
        lock=[stat(lock).st_dev, stat(lock).st_ino],
        start=(root / "stat").read_text().rsplit(")", 1)[1].split()[19],
    )


@contextmanager
def released_task(prepared):
    """同时检查进程已退出、锁已释放和原任务的领取记录，保护交接期间不被再次领取。"""
    plan = Closeout.model_validate(prepared["request"])
    task = prepared["task"]
    root = Path("/proc") / str(plan.task_pid)
    required(
        not root.exists()
        and sha256_file(plan.task_program) == task["program"]
        and [plan.task_lock.stat().st_dev, plan.task_lock.stat().st_ino]
        == task["lock"],
        "原处置进程仍在或运行文件已变化",
    )
    with plan.task_lock.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        claim = read_json(plan.task_receipt)
        required(
            claim["client"] == plan.client
            and datetime.fromisoformat(prepared["terms"]["opened"])
            <= datetime.fromisoformat(claim["at"])
            <= datetime.now(UTC)
            < plan.takeover_before,
            "领取身份或交接时间不符",
        )
        yield plan


def sender(db, target, name):
    """只接受原账户独占的同名策略日志。"""
    required(
        db.execute(
            "SELECT deployment,release,journal,ledger FROM active_sender"
        ).fetchall()
        == [(target.deployment_id, name, name, "")],
        "接管需要唯一登记的原发送者",
    )
    for table in ("broker_submissions", "broker_cancellations"):
        required(
            not db.execute(f"SELECT 1 FROM {table} WHERE result IS NULL").fetchone(),
            "提交或撤销仍未核实",
        )


def closing_history(db, plan):
    """保存原申请、撤销和逐笔摘要。事先核准的退出及其费用单独核对。"""
    orders = db.execute(
        "SELECT client_id,request,result FROM broker_submissions "
        "WHERE client_id!=? ORDER BY client_id",
        (plan.client,),
    ).fetchall()
    cancels = db.execute(
        "SELECT order_id,requested_at,result FROM broker_cancellations "
        "ORDER BY order_id"
    ).fetchall()
    entries = [
        row
        for row in db.execute(
            "SELECT id,body FROM broker_statement_entries ORDER BY id"
        )
        if json.loads(row[1]).get("client_order_id") != plan.client
    ]
    return digest([orders, cancels, entries])


def previous_release(root, target, plan):
    """核实同一模拟账户、交易制度和风险限制；策略参数以已登记目标发布为准。"""
    name = plan.release
    record = read_json(root / "releases" / (name + ".json"))
    path = root / "release_bundles" / name
    verify_release(path, record["sha256"])
    source = load_deployment_manifest(path / "deployment.yaml")
    required(
        name == source.release_id == record["release_id"]
        and name != target.release_id
        and source.account_digest == target.account_digest
        and source.deployment_id == target.deployment_id == record["deployment_id"]
        and source.strategy_id == target.strategy_id
        and source.environment == target.environment == "paper"
        and source.broker == target.broker
        and target.broker.kind == "ibkr"
        and source.deployment_hook == target.deployment_hook
        and source.risk_limits == target.risk_limits
        and set(source.symbols) <= set(target.symbols),
        "原账户、已验合约、风险、策略或券商参数不一致",
    )
    return source, record["sha256"]


def preview_closeout(registry, target, request, binding):
    """只允许原持仓及底仓、唯一受阻保护单和已说明的系统故障，不允许新增写入者。"""
    from qrs.brokers.adapters.ibkr.connection_profiles import ConnectionProfiles

    plan = Closeout.model_validate(request)
    root = registry.directory(target.deployment_id)
    previous, old_hash = previous_release(root, target, plan)
    profile = ConnectionProfiles().get(previous.broker.parameters["profile"])
    required(
        profile.account_digest == target.account_digest
        and profile.environment.value == "paper"
        and plan.market_client != profile.client_id
        and not any(
            p.client_id == plan.market_client and p.gateway_id == profile.gateway_id
            for p in ConnectionProfiles().all()
        ),
        "行情专用客户号不可用",
    )
    source = journal(root, previous)
    last = source.latest_event("vnpy_shutdown")
    cp = source.latest_event("vnpy_checkpoint")
    blocked = source.latest_event("order_processing_result")
    intent = cp.payload["instructions"]["intents"][plan.blocked]
    required(
        cp.sequence < blocked.sequence < last.sequence
        and last.payload["state"] == "pending"
        and last.payload.get("error")
        and blocked.payload["client_id"] == plan.blocked
        and blocked.payload["phase"] == "not_submitted"
        and blocked.payload["status"] == "blocked"
        and blocked.payload["processing_reason"] == plan.failure_reason
        and intent["symbol"] == plan.symbol
        and intent["side"] == "sell"
        and intent["order_type"] == "stop"
        and intent["reduce_only"]
        and Decimal(str(intent["quantity"])) == plan.quantity
        and plan.blocked not in cp.payload["instructions"]["done"]
        and plan.client not in cp.payload["instructions"]["intents"],
        "未核实原始保护责任或停机故障",
    )
    task = task_identity(plan)
    dbpath = account_database(registry.settings, registry.get(target.deployment_id))
    with closing(sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        sender(db, target, plan.release)
        verify_stop(db, binding["sequence"])
        chain = control_chain(db)
        required(
            [item.reason for _, item, _ in chain[-3:]]
            == [
                "strategy_runtime_failed:" + last.payload["error"],
                "strategy_session_stopping",
                "strategy_session_finished_requires_review",
            ]
            and len(chain) >= 4
            and chain[-4][1].state == "armed"
            and not db.execute(
                "SELECT 1 FROM broker_submissions WHERE client_id IN (?,?)",
                (plan.client, plan.blocked),
            ).fetchone(),
            "原停机链不符、退出已领取或保护写出无法排除",
        )
        snapshot = latest_snapshot(db)
        positions = {p["symbol"]: p["quantity"] for p in snapshot["positions"]}
        reserve = set(previous.risk_limits.allocation_excluded_symbols)
        rows = [
            BrokerStatementEntry.model_validate_json(raw)
            for (raw,) in db.execute("SELECT body FROM broker_statement_entries")
        ]
        entries = [r for r in rows if r.kind == "fill" and r.order_id == plan.entry]
        required(
            not snapshot["open_orders"]
            and len(positions) == len(snapshot["positions"])
            and set(positions) - reserve == {plan.symbol}
            and Decimal(positions[plan.symbol]) == plan.quantity
            and all(Decimal(n) > 0 for n in positions.values())
            and entries
            and all(
                r.symbol == plan.symbol
                and r.quantity > 0
                and r.entry_id in cp.payload["fills"]
                for r in entries
            )
            and sum(r.quantity for r in entries) == plan.quantity,
            "原票、实际持仓或底仓不符",
        )
        history = closing_history(db, plan)
        stops = digest([raw for _, _, raw in chain])
    control = registry.control(target.deployment_id)
    required(
        control["state"] == "paused"
        and control["revision"] == binding["control"]
        and not (root / "journals" / target.release_id / "events.sqlite3").exists(),
        "准备期间部署已改变或目标已有运行",
    )
    return dict(
        source=plan.release,
        source_sha256=old_hash,
        source_tip=last.digest,
        source_sequence=last.sequence,
        checkpoint=cp.digest,
        blocked=blocked.digest,
        history=history,
        controls=stops,
        closing_events=["unfinished_strategy_shutdown"],
        task=task,
        positions=positions,
        cash=snapshot["account"]["cash_by_currency"],
        observation_at=snapshot["account"]["observed_at"],
        settlement=previous_close(
            plan.close_receipt,
            source,
            positions,
            old_hash,
            datetime.now(UTC),
            registry=registry,
            cash=snapshot["account"]["cash_by_currency"],
        ),
        request=plan.model_dump(mode="json"),
        takeover_before=plan.takeover_before.isoformat(),
    )


def previous_close(path, source, positions, source_hash, now, *, registry, cash):
    """原时段分钟用于策略规则。单独签收的整户日报用于收盘比例和权益。"""
    import math

    import exchange_calendars as calendars

    evidence = read_json(path)
    session = evidence["session"]
    cal = calendars.get_calendar("XNYS")
    opened = cal.session_open(session).to_pydatetime()
    closed = cal.session_close(session).to_pydatetime()
    confirmed = datetime.fromisoformat(evidence["checked_at"])
    minute = source.latest_payload("market_input_state")["state"]["input"]
    through = datetime.fromisoformat(minute["through"])
    active = {name.removesuffix(".SMART") for name in minute["daily_symbols"]}
    required(
        path.is_absolute()
        and path.is_file()
        and source_hash == evidence["release"]
        and opened <= through < closed <= confirmed <= now
        and (through - opened).total_seconds() % 60 == 0
        and active
        and len(active) == len(minute["daily_symbols"])
        and active | set(positions) == set(evidence["files"]),
        "原发布、收盘范围、交易日或可知水位不符",
    )
    expected = list(range(int(opened.timestamp()), int(closed.timestamp()), 60))
    result = {}
    contracts = {}
    for symbol, ref in evidence["files"].items():
        item = path.parent / (symbol + ".json")
        required(
            item.resolve().parent == path.parent.resolve()
            and sha256_file(item) == ref["sha256"],
            "原始收盘行情文件不符",
        )
        data = read_json(item)
        bars = data["bars"]
        required(
            data["symbol"] == symbol
            and data["con_id"] > 0
            and data["price_semantics"] == "ibkr_trades_split_adjusted"
            and data["what_to_show"] == "TRADES"
            and data["bar_size"] == "1 min"
            and data["completion"]
            and datetime.fromisoformat(data["start"]) == opened
            and datetime.fromisoformat(data["end"]) == closed
            and closed
            <= datetime.fromisoformat(data["requested_at"])
            <= datetime.fromisoformat(data["received_at"])
            <= confirmed
            and [int(b["date"]) for b in bars] == expected
            and len(bars) == ref["count"]
            and all(
                0
                < b["low"]
                <= min(b["open"], b["close"])
                <= max(b["open"], b["close"])
                <= b["high"]
                and all(
                    math.isfinite(float(b[k]))
                    for k in ("open", "close", "low", "high", "volume")
                )
                and float(b["volume"]) >= 0
                for b in bars
            ),
            "原始交易分钟不连续、价格无效或时间不符 " + symbol,
        )
        contracts[symbol] = data["con_id"]
        volume = sum(Decimal(str(b["volume"])) for b in bars)
        if symbol in positions:
            required(volume > 0, "收盘持仓没有实际成交量")
            result[symbol] = dict(close=bars[-1]["close"], volume=float(volume))
    required(len(set(contracts.values())) == len(contracts), "相同合约对应多个证券")
    held = sum(
        Decimal(str(row["close"])) * Decimal(positions[s]) for s, row in result.items()
    )
    proof = dict(
        session=session,
        closed=closed.isoformat(),
        through=through.isoformat(),
        received_at=confirmed.isoformat(),
        closing=result,
        held=str(held),
        equity=None,
        unreplayed_minutes=int((closed - through).total_seconds() // 60),
        contracts=contracts,
        receipt=sha256_file(path),
    )
    if "statement" in evidence:
        statement = evidence["statement"]
        instance = registry.get(source.config.deployment_id)
        proof.update(
            statement_valuation(
                registry.settings, instance, statement, proof, positions, cash, now
            )
        )
    return proof


def statement_valuation(settings, instance, ref, proof, positions, cash, now):
    """接受已登记且已对平逐笔的同账户日报，保留分钟估值与正式日结估值的差异。"""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from qrs.brokers.accounts import evidence
    from qrs.deployment.observation.statement_sources import (
        load_activity,
        selected_sources,
    )

    received = datetime.fromisoformat(ref["received_at"])
    day = datetime.fromisoformat(proof["session"]).date()
    start = datetime.combine(day, datetime.min.time(), ZoneInfo(instance.timezone))
    end = start + timedelta(days=1)
    required(
        instance.environment == "paper"
        and datetime.fromisoformat(proof["closed"]) <= received <= now
        and ref in selected_sources(settings, instance),
        "原账户日报未登记或接收时间异常",
    )
    activity = load_activity(settings, instance, [ref])
    required(len(activity.periods) == 1, "补结必须使用当日独立日报")
    (period,) = activity.periods
    nav = next((v for v in period.net_assets if v.day == day), None)
    required(
        period.start == period.end == day
        and nav
        and nav.positions is not None
        and nav.total > 0
        and len(nav.positions) == len(positions)
        and {p.symbol: p.quantity for p in nav.positions}
        == {k: Decimal(v) for k, v in positions.items()}
        and all(
            proof["contracts"][p.symbol] == p.con_id
            and p.currency == instance.currency
            and p.fx_rate == 1
            and p.quantity * p.mark_price == p.value
            for p in nav.positions
        ),
        "原账户日报持仓、合约或交易日不符",
    )
    balances = {
        v.currency: v.ending for v in period.cash if v.currency != "BASE_SUMMARY"
    }
    required(
        balances.keys() == cash.keys()
        and all(
            abs(balances[k] - Decimal(amount))
            <= (Decimal("0.0001") if k == "USD" else 0)
            for k, amount in cash.items()
        ),
        "原账户日报分币种现金不符",
    )
    path = account_database(settings, instance)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        version = evidence.version(db, start, end, account=instance.account_digest)
        required(
            version
            and any(
                row[-1] == ref["sha256"]
                and row[6:8] == (evidence.instant(start), evidence.instant(end))
                for row in evidence.checks(db, start, end)
            ),
            "原日报的逐笔分区尚未签收",
        )
    return dict(
        statement=ref,
        execution_version=version,
        equity=str(nav.total),
        held=str(nav.stock),
        minute_held=proof["held"],
        official_marks={p.symbol: str(p.mark_price) for p in nav.positions},
        received_at=max(
            datetime.fromisoformat(proof["received_at"]), received
        ).isoformat(),
    )
