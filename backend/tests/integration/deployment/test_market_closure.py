"""用合成模拟账户核对休市证据、账户隔离、历史缺口和迟到事实。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from qrs.brokers.adapters.ibkr.execution_history import (
    ExecutionCoverageGap,
    ExecutionHistory,
    report_coverage,
)
from qrs.brokers.adapters.ibkr.market_closure import closure_end
from qrs.brokers.contracts import BrokerStatementEntry
from qrs.brokers.risk.stop import KillSwitchStore
from qrs.config import Settings
from qrs.data.instruments.clock import SimulationClock
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.observation.broker_observation import account_database
from qrs.deployment.observation.market_closure import certify_closures
from qrs.io import write_json
from qrs.storage.event_journal import EventJournal

START = datetime(2026, 12, 12, 5, tzinfo=UTC)
END = START + timedelta(days=2)
SINCE = START - timedelta(days=1)
NOW = END + timedelta(hours=4)
ACCOUNT = "a" * 20


@pytest.fixture
def sample(tmp_path):
    """真实结构的账户库和事件摘要链，周五有报表，周一只有开盘前快照。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    instance = SimpleNamespace(
        deployment_id="demo",
        environment="paper",
        account_digest=ACCOUNT,
        calendar="XNYS",
        timezone="America/New_York",
    )
    root = settings.storage_root / "deployments/demo"
    root.mkdir(parents=True)
    write_json(root / "control.json", {"state": "paused"})
    clock = SimulationClock(START - timedelta(hours=6))
    db = account_database(settings, instance)
    switch = KillSwitchStore(db, clock=clock)
    switch.halt("weekly")
    identity = JournalIdentity(
        deployment_id="demo", strategy_id="fixture", release_id="v1", created_at=SINCE
    )
    journal = EventJournal(identity, root / "journals/v1", clock=clock)
    journal.append("deployment_contract", {})
    clock.advance(START + timedelta(hours=1))
    journal.append("vnpy_checkpoint", {})
    adapter = SimpleNamespace(
        config=SimpleNamespace(account_digest=ACCOUNT, environment="paper"),
        allow_orders=False,
    )
    h = ExecutionHistory(db, adapter, None, "US/Eastern")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
        CREATE TABLE broker_observations(at TEXT PRIMARY KEY,body TEXT);
        CREATE TABLE broker_submissions(client_id TEXT,request TEXT,result TEXT);
        CREATE TABLE broker_cancellations(order_id TEXT,requested_at TEXT,result TEXT);
        CREATE TABLE broker_statement_entries(id TEXT, body TEXT, recorded_at TEXT);
        CREATE TABLE active_sender(id INTEGER,deployment TEXT,journal TEXT);
        INSERT INTO active_sender VALUES(1,'demo','v1');
        """)
        conn.execute(
            "INSERT INTO ibkr_execution_reports VALUES ('friday',?,?,'US/Eastern')",
            (SINCE.isoformat(), START.isoformat()),
        )
        for n, t in enumerate(
            (
                START - timedelta(hours=3),
                START + timedelta(hours=5),
                END + timedelta(hours=1),
            )
        ):
            raw = dict(
                account=dict(
                    account_id=ACCOUNT,
                    observed_at=t.isoformat(),
                    currency="USD",
                    equity=500,
                    cash=100 + n,
                    available_funds=80,
                    cash_by_currency={"USD": 10, "HKD": 700},
                ),
                open_orders=[],
                positions_complete=True,
                positions=[
                    dict(position_id="p", symbol="A", quantity=2, average_price=50)
                ],
            )
            conn.execute(
                "INSERT INTO broker_observations VALUES(?,?)",
                (t.isoformat(), json.dumps(raw)),
            )
    return SimpleNamespace(
        settings=settings,
        instance=instance,
        history=h,
        db=db,
        journal=journal,
        clock=clock,
        switch=switch,
    )


def certify(sample):
    """仅走真实证明入口。"""
    return certify_closures(
        sample.settings, sample.instance, sample.history, SINCE, NOW
    )


def test_closure_separate_and_scoped(sample):
    """周一盘前可核清周末，周一已结后仍须逐笔分区，实盘不得使用。"""
    history = sample.history
    with pytest.raises(ExecutionCoverageGap):
        history.read(SINCE, END, END, [], NOW, {})
    for _ in range(2):
        assert certify(sample) == [(START.isoformat(), END.isoformat())]
    assert history.read(SINCE, END, END, [], NOW, {}) == []
    assert report_coverage(sample.db, NOW)["state"] == "missing"
    assert report_coverage(sample.db, NOW, paper_account=ACCOUNT)["state"] == "verified"
    with closing(sqlite3.connect(sample.db)) as db:
        assert db.execute("SELECT count(*) FROM ibkr_execution_reports").fetchone() == (
            1,
        )
        assert db.execute("SELECT count(*) FROM ibkr_market_closures").fetchone() == (
            1,
        )
    assert sample.switch.status().state == "halted"
    later = END + timedelta(days=1)
    with pytest.raises(
        ExecutionCoverageGap, match="2026-12-14T05:00.*2026-12-15T05:00"
    ):
        history.read(SINCE, later, later, [], later, {})
    history.adapter.config.environment = "live"
    with pytest.raises(ExecutionCoverageGap):
        history.read(SINCE, END, END, [], NOW, {})


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM broker_observations WHERE at<'2026-12-12T05:00:00+00:00'",
        "DELETE FROM broker_observations WHERE at>='2026-12-14T05:00:00+00:00'",
        "UPDATE broker_observations SET "
        "body=json_set(body,'$.account.cash_by_currency.HKD',701) WHERE at LIKE "
        "'2026-12-12%'",
        "UPDATE broker_observations SET "
        "body=json_set(body,'$.positions[0].quantity',1) WHERE at LIKE '2026-12-14%'",
        "UPDATE broker_observations SET "
        "body=json_remove(body,'$.account.cash_by_currency')",
        "UPDATE broker_observations SET "
        "body=json_set(body,'$.account.account_id','other')",
        "UPDATE broker_observations SET body=json_set(body,'$.positions_complete',0)",
        "UPDATE broker_observations SET "
        "body=json_set(body,'$.open_orders',json('[{}]'))",
        "DELETE FROM deployment_kill_switch_events",
        "INSERT INTO broker_submissions VALUES ('unknown','{}',NULL)",
        "INSERT INTO broker_cancellations VALUES "
        "('ticket','2026-12-12T12:00:00Z','{}')",
        "INSERT INTO broker_cancellations VALUES "
        "('ticket','2026-12-11T12:00:00Z',NULL)",
        "DELETE FROM active_sender",
    ],
)
def test_missing_or_conflicting_evidence(sample, change):
    """快照、原币、原票、停单或归属任一不符即拒绝。"""
    with closing(sqlite3.connect(sample.db)) as db, db:
        db.execute(change)
    with pytest.raises(ValueError):
        certify(sample)
    assert report_coverage(sample.db, NOW, paper_account=ACCOUNT)["state"] == "missing"


def test_rearmed_and_halted_again(sample):
    """只看最终停单状态不能证明全程停单。"""
    sample.switch.resume(confirm=True, operator="test")
    sample.clock.advance(START + timedelta(hours=2))
    sample.switch.halt("again")
    with pytest.raises(ValueError, match="停单记录"):
        certify(sample)


def test_order_log_required(sample):
    """订单日志中有提交时，持仓未变也不能放行。"""
    sample.journal.append("vnpy_submission", {})
    with pytest.raises(ValueError, match="未核清"):
        certify(sample)


def test_late_record(sample):
    """晚到费用保留原件并撤销休市判断。"""
    certify(sample)
    row = BrokerStatementEntry(
        entry_id="ibkr-fee:late",
        occurred_at=START,
        kind="fee",
        currency="USD",
        cash_amount=-1,
        source="fixture",
    )
    with pytest.raises(ValueError, match="流水"):
        sample.history.read(SINCE, END, END, [row], NOW, {})
    with closing(sqlite3.connect(sample.db)) as db:
        assert db.execute("SELECT id FROM broker_statement_entries").fetchone() == (
            row.entry_id,
        )
    with pytest.raises(ValueError, match="流水"):
        report_coverage(sample.db, NOW, paper_account=ACCOUNT)


def test_calendar():
    """跨夏令时周末为 47 小时，完整假日可核，早收日和进行中的休市不可核。"""
    spring = datetime(2026, 3, 7, 5, tzinfo=UTC)
    holiday = datetime(2026, 11, 26, 5, tzinfo=UTC)
    assert closure_end(spring, NOW) == spring + timedelta(hours=47)
    assert closure_end(holiday, NOW) == holiday + timedelta(days=1)
    assert closure_end(holiday + timedelta(days=1), NOW) is None
    assert closure_end(START, END - timedelta(seconds=1)) is None
    assert closure_end(START + timedelta(minutes=1), NOW) is None


def test_backdated_journal_record(sample):
    """已签收后日志回填影响执行和就绪两条读取路径。"""
    certify(sample)
    sample.journal.append("vnpy_submission", {})
    with pytest.raises(ValueError, match="回填"):
        report_coverage(sample.db, NOW, paper_account=ACCOUNT)
    with pytest.raises(ValueError, match="回填"):
        sample.history.read(SINCE, END, END, [], NOW, {})


def test_other_account(sample):
    """隔离不同模拟账户，即使日历和时区一致也不共享证据。"""
    certify(sample)
    with pytest.raises(ValueError, match="账户"):
        report_coverage(sample.db, NOW, paper_account="b" * 20)


@pytest.mark.parametrize("target", ["active", "allow_orders", "live", "other_calendar"])
def test_refuse_ineligible_context(sample, target):
    """只有明确选择的停单、只读模拟账户及纽约日历可以签收。"""
    if target == "active":
        path = sample.settings.storage_root / "deployments/demo/control.json"
        write_json(path, {"state": "active"})
    elif target == "allow_orders":
        sample.history.adapter.allow_orders = True
    elif target == "live":
        sample.history.adapter.config.environment = "live"
    else:
        sample.instance.calendar = "24/7"
    with pytest.raises((ValueError, PermissionError)):
        certify(sample)
    assert report_coverage(sample.db, NOW, paper_account=ACCOUNT)["state"] == "missing"


def test_late_cash_change(sample):
    """证明签收后补录的原币余额变化仍会阻断。"""
    certify(sample)
    with closing(sqlite3.connect(sample.db)) as db, db:
        db.execute(
            "UPDATE broker_observations SET "
            "body=json_set(body,'$.account.cash_by_currency.USD',30) WHERE at=?",
            ((START + timedelta(hours=5)).isoformat(),),
        )
    with pytest.raises(ValueError, match="原币现金"):
        sample.history.read(SINCE, END, END, [], NOW, {})


def test_shutdown_after_runtime_failure(sample):
    """运行异常后的多次停单保留首次否决，替换开关为后续审计必须拒绝。"""
    certify(sample)
    sample.clock.advance(NOW)
    sample.switch.resume(confirm=True, operator="test")
    first = sample.switch.halt("strategy_runtime_failed:RuntimeError")
    sample.switch.halt("strategy_session_stopping")
    sample.switch.halt("strategy_session_finished_requires_review")
    assert sample.switch.status() == first
    assert sample.history.read(SINCE, END, END, [], NOW, {}) == []
    with closing(sqlite3.connect(sample.db)) as db, db:
        db.execute(
            "UPDATE deployment_kill_switches SET body=(SELECT body FROM "
            "deployment_kill_switch_events ORDER BY sequence DESC LIMIT 1)"
        )
    with pytest.raises(ValueError, match="停单审计"):
        sample.history.read(SINCE, END, END, [], NOW, {})


def test_calendar_with_holiday_report():
    """只有日报已覆盖周五假期，才允许从周六起核验余下两天。"""
    start = datetime(2026, 12, 26, 5, tzinfo=UTC)
    end = start + timedelta(days=2)
    assert closure_end(start, end) is None
    assert closure_end(start, end, reported=True) == end
    assert closure_end(start, end - timedelta(seconds=1), reported=True) is None
    assert closure_end(end, end + timedelta(days=1), reported=True) is None


def protected_sample(sample, *, stop=True):
    """休市前记两股原票，券商只回显订单条款，不回显本地减仓标志。"""
    from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus

    request = BrokerOrderRequest(
        client_order_id="s1",
        symbol="A",
        side="sell",
        quantity=2,
        order_type="stop",
        stop_price=48,
        time_in_force="gtc",
        reduce_only=stop,
    )
    order = BrokerOrderStatus(
        order_id="77:1", request=request, state="open", broker_status="PreSubmitted"
    )
    journal = EventJournal(
        sample.journal.config.model_copy(update={"release_id": "prior"}),
        sample.settings.storage_root / "deployments/demo/journals/prior",
        clock=SimulationClock(START - timedelta(hours=8)),
    )
    journal.append("vnpy_submission", dict(request=request.model_dump(mode="json")))
    native = order.model_dump(mode="json")
    native["request"]["reduce_only"] = False
    with closing(sqlite3.connect(sample.db)) as db, db:
        db.execute(
            "INSERT INTO broker_submissions VALUES(?,?,?)",
            ("s1", request.model_dump_json(), order.model_dump_json()),
        )
        db.execute(
            "UPDATE broker_observations SET "
            "body=json_set(body,'$.open_orders',json(?))",
            (json.dumps([native]),),
        )


def test_protected_closure(sample):
    """仅承认两端和全部中间快照从未变动、按原票核实的全额止损。"""
    protected_sample(sample)
    assert certify(sample) == [(START.isoformat(), END.isoformat())]
    assert sample.history.read(SINCE, END, END, [], NOW, {}) == []
    with closing(sqlite3.connect(sample.db)) as db, db:
        db.execute(
            "UPDATE broker_observations SET body=json_set(body,"
            "'$.open_orders[0].request.stop_price',47) WHERE rowid=2"
        )
    with pytest.raises(ValueError, match="保护"):
        sample.history.read(SINCE, END, END, [], NOW, {})


@pytest.mark.parametrize(
    "field,value",
    [
        ("request.stop_price", 49),
        ("order_id", "77:2"),
        ("request.quantity", 1),
        ("request.time_in_force", "day"),
        ("broker_status", "PendingCancel"),
        ("filled_quantity", 1),
        ("request.side", "buy"),
        ("request.client_order_id", "other"),
    ],
)
def test_closure_invalid_stop(sample, field, value):
    """即使每份快照相同，原单身份、条款、数量或状态不符也拒绝。"""
    protected_sample(sample)
    with closing(sqlite3.connect(sample.db)) as db, db:
        db.execute(
            "UPDATE broker_observations SET body=json_set(body,?,?)",
            ("$.open_orders[0]." + field, value),
        )
    with pytest.raises(ValueError):
        certify(sample)


def test_unowned_stop(sample):
    """只有原始请求明确保护用途时才可延续。"""
    protected_sample(sample, stop=False)
    with pytest.raises(ValueError, match="原票"):
        certify(sample)


@pytest.mark.parametrize("receipt", ["matched", "wrong", "absent"])
def test_settled_manual_order(sample, receipt):
    """原始提交缺时刻时，要求早于休市的结清交接和独立、等量的终态记录。"""
    from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus

    req = BrokerOrderRequest(
        client_order_id="manual",
        symbol="A",
        side="buy",
        quantity=1,
        order_type="limit",
        limit_price=46,
    )
    order = BrokerOrderStatus(order_id="2:7", request=req, state="open")
    canceled = order.model_copy(update={"state": "canceled"})
    t = START - timedelta(hours=7)
    journal = EventJournal(
        sample.journal.config.model_copy(update={"release_id": "next"}),
        sample.settings.storage_root / "deployments/demo/journals/next",
        clock=SimulationClock(t),
    )
    journal.append(
        "settled_release_handoff",
        dict(
            to_release="next",
            authorization="halted",
            strategy_state="settled",
            baseline="preserved",
            verified_at=t.isoformat(),
            terminal_orders={"manual": canceled.model_dump(mode="json")},
        ),
    )
    with closing(sqlite3.connect(sample.db)) as db, db:
        db.execute(
            "INSERT INTO broker_submissions VALUES(?,?,?)",
            ("manual", req.model_dump_json(), order.model_dump_json()),
        )
        if receipt != "absent":
            db.execute(
                "INSERT INTO broker_cancellations VALUES(?,?,?)",
                (
                    "2:7:manual",
                    (t - timedelta(seconds=10)).isoformat(),
                    (canceled if receipt == "matched" else order).model_dump_json(),
                ),
            )
    if receipt == "matched":
        assert certify(sample) == [(START.isoformat(), END.isoformat())]
    else:
        with pytest.raises(ValueError):
            certify(sample)
