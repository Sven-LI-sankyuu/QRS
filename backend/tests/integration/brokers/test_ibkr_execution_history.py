"""同一隔离账户在两个交易日重建 IBKR 适配器，核对原生执行、离线成交和费用。"""

import hashlib
import json
import queue
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus
from qrs.data.instruments.clock import SimulationClock

DAY = datetime(2026, 12, 9, 14, 30, tzinfo=UTC)


def select_reports(folder, *names):
    """目录只消费明确登记的原件，未知文件不能改变历史结论。"""
    (folder / "execution-sources.json").write_text(
        json.dumps(
            {
                name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
                for name in names
            }
        )
    )


def activity(*, account="DUFIXTURE", day="20261209", trades=True):
    """生成仅含合成交易的标准 Activity Flex 信封。"""
    root = ET.Element("FlexQueryResponse", type="AF")
    statements = ET.SubElement(root, "FlexStatements", count="1")
    node = ET.SubElement(
        statements,
        "FlexStatement",
        accountId=account,
        fromDate=day,
        toDate=day,
        whenGenerated="20261210;010000",
    )
    if trades:
        ET.SubElement(node, "Trades")
    return root


def trade(root, execution, at, fee, price="10"):
    """两笔成交来自同一张两股订单，金额、日期和原始费用可独立验算。"""
    ET.SubElement(
        root.find(".//Trades"),
        "Trade",
        levelOfDetail="EXECUTION",
        assetCategory="STK",
        conid="1",
        symbol="A",
        buySell="BUY",
        quantity="1",
        tradePrice=price,
        currency="USD",
        ibCommission=fee,
        ibCommissionCurrency="USD",
        proceeds=str(-Decimal(price)),
        fifoPnlRealized="0",
        tradeDate="20261209",
        dateTime="20261209;" + at,
        ibExecID=execution,
        orderReference="original",
    )


def test_ibkr_reconnect_offline_fill_and_late_commission(tmp_path):
    """原查询起点跨日保留，空目录与残缺报表不签收；晚费与离线逐笔各只记一次。"""
    pytest.importorskip("ibapi")

    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.config import Settings
    from qrs.deployment.definition.deployment_registry import Deployment, Deployments
    from qrs.deployment.definition.manifest import DeploymentManifest
    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

    settings = Settings(tmp_path / "backend", tmp_path / "storage")
    settings.ensure_directories()
    path = tmp_path / "official"
    path.mkdir()
    clock = SimulationClock(DAY)
    config = dict(
        environment="paper",
        host="localhost",
        port=7497,
        client_id=2,
        account="DUFIXTURE",
    )
    account_digest = IbkrConnectionConfig.model_validate(config).account_digest
    Deployments(settings).create(
        Deployment(
            deployment_id="test",
            name="test",
            environment="paper",
            account_digest=account_digest,
            currency="USD",
            baseline_at=DAY,
            started_at=DAY,
        )
    )
    manifest = DeploymentManifest(
        deployment_id="test",
        release_id="history",
        account_digest=account_digest,
        broker={
            "kind": "ibkr",
            "parameters": {
                "config": config,
                "execution_reports": str(path),
                "report_timezone": "UTC",
                "execution_timezone": "UTC",
            },
        },
        risk_limits={"max_order_notional": 1000},
    )
    ticket = BrokerOrderStatus(
        order_id="2:7",
        request=BrokerOrderRequest(
            client_order_id="original",
            symbol="A",
            quantity=2,
            side="buy",
            order_type="market",
        ),
        state="open",
    )

    def connect(rows):
        """每次创建空内存缓存的新客户端，磁盘账户及官方报表保留。"""
        from threading import Condition

        session = Mock(
            owned={},
            output=queue.Queue(),
            condition=Condition(),
            execution_request=100,
            observation_generation=0,
            transport_lost=False,
            failure=None,
            account_refreshing=False,
        )

        def snapshot():
            """模拟重连后完整快照携带的请求身份及实际接收时刻。"""
            session.execution_request += 1
            at = datetime.now(UTC).isoformat()
            return session.snapshot.return_value | dict(
                account_digest=account_digest,
                client_id=2,
                environment="paper",
                started_at=at,
                completed_at=at,
                execution_request=session.execution_request,
            )

        session.snapshot.side_effect = snapshot
        session.snapshot.return_value = {
            "account": {"currency": "USD", "equity": "1000", "available_funds": "1000"},
            "account_values": {"TotalCashValue:USD": "1000"},
            "positions": [],
            "portfolio": [],
            "executions": rows,
            "open_orders": [],
            "completed_orders": [],
        }
        session.client.isConnected.return_value = True
        session.cash_balances.return_value = {"USD": "1000"}
        adapter = manifest.create_broker(settings, session=session)
        deployment = BrokerDeploymentSession(settings, manifest, adapter, clock=clock)
        deployment.connect()
        return adapter

    first = connect(
        [
            dict(
                exec_id="exec1",
                order_id=7,
                client_id=2,
                order_ref="original",
                broker_time="20261209-14:30:00",
                contract={
                    "secType": "STK",
                    "conId": 1,
                    "currency": "USD",
                    "symbol": "A",
                },
                quantity=1,
                price=10,
                side="BOT",
            )
        ]
    )
    since = DAY - timedelta(minutes=1)
    with closing(sqlite3.connect(first.native.history.database)) as db, db:
        db.execute(
            "INSERT INTO broker_submissions VALUES(?,?,?)",
            ("original", ticket.request.model_dump_json(), ticket.model_dump_json()),
        )

    (observed,) = first.fetch_statement_entries(since, DAY + timedelta(microseconds=1))
    assert observed.commission is None and observed.order_id == "2:7"
    with pytest.raises(ValueError, match="唯一权威回执"):
        first.order_status(ticket.order_id, ticket.request)
    clock.advance(DAY + timedelta(days=1))
    second = connect([])
    end = clock.now()
    with pytest.raises(ValueError, match="2026-12-09T14:29:00.*2026-12-10T00:00:00"):
        second.fetch_statement_entries(since, end)
    report = path / "official.xml"
    for invalid, why in [
        (activity(trades=False), "分区"),
        (activity(account="DUOTHER"), "账户"),
        (activity(), "已保存成交"),
    ]:
        report.write_bytes(ET.tostring(invalid))
        # 每份矛盾报表都在独立副本核验，禁止用后继成功抹掉反证。
        from qrs.brokers.adapters.ibkr.execution_history import ExecutionHistory

        sample = tmp_path / (why + ".sqlite3")
        with (
            closing(sqlite3.connect(first.native.history.database)) as src,
            closing(sqlite3.connect(sample)) as dst,
        ):
            src.backup(dst)
        select_reports(path, report.name)
        with pytest.raises(ValueError, match=why):
            ExecutionHistory(sample, second, path, "UTC").read(
                since, end, end, [], end, {}
            )
    root = activity()
    trade(root, "exec1", "143000", "-0.15")
    trade(root, "exec2", "163000", "-0.17", "12")
    report.write_bytes(ET.tostring(root))
    select_reports(path, report.name)
    rows = second.fetch_statement_entries(since, end)
    assert [r.order_id for r in rows] == ["2:7"] * 4
    assert [r.entry_id for r in rows] == [
        "ibkr-execution:exec1",
        "ibkr-fee:exec1",
        "ibkr-execution:exec2",
        "ibkr-fee:exec2",
    ]
    status = second.order_status(ticket.order_id, ticket.request)
    assert (
        status.state == "filled"
        and status.filled_quantity == 2
        and status.average_price == 11
    )
    assert rows[0] == observed and rows[2].source == "ibkr_flex_execution"
    assert [r.cash_amount for r in rows] == list(
        map(Decimal, ["-10", "-0.15", "-12", "-0.17"])
    )
    assert rows[1].linked_entry_id == rows[0].entry_id
    second.session.output.put(
        ("broker_fee", dict(exec_id="exec1", commission=0.15, currency="USD"))
    )
    assert second.fetch_statement_entries(since, end) == rows
    raw = report.read_bytes()
    report.unlink()
    with pytest.raises(ValueError, match="原件"):
        connect([]).fetch_statement_entries(since, end)
    report.write_bytes(raw)
    assert connect([]).fetch_statement_entries(since, end) == rows
    with pytest.raises(ValueError, match="缺少权威覆盖"):
        second.fetch_statement_entries(since - timedelta(days=1), end)
    # 可信反证使相应期间失效，原流水仍保留。
    second.session.output.put(
        ("broker_fee", dict(exec_id="exec2", commission=0.99, currency="USD"))
    )
    with pytest.raises(ValueError, match="冲突"):
        second.fetch_statement_entries(since, end)
    with pytest.raises(ValueError, match="冲突"):
        connect([]).fetch_statement_entries(since, end)
    with closing(sqlite3.connect(first.native.history.database)) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM broker_statement_entries"
        ).fetchone() == (4,)
    first.disconnect()
    second.disconnect()


def test_split_statement_gap_requires_continuous_original(tmp_path):
    """按日拆分只签收周五、周一，跨周末的完整原件才补齐两天。"""
    import hashlib
    from types import SimpleNamespace

    from qrs.brokers.adapters.ibkr.execution_history import (
        ExecutionHistory,
        report_coverage,
    )

    digest = hashlib.sha256(b"DUFIXTURE").hexdigest()[:20]
    adapter = SimpleNamespace(config=SimpleNamespace(account_digest=digest))
    database = tmp_path / "account.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE broker_statement_entries(id TEXT, body TEXT)")
    start = datetime(2026, 12, 11, 5, tzinfo=UTC)
    end = start + timedelta(days=4)
    now = end + timedelta(hours=2)
    root = activity(day="20261211")
    parts = root.find("FlexStatements")
    parts.set("count", "2")
    parts.append(activity(day="20261214").find(".//FlexStatement"))
    for node in parts:
        node.set("whenGenerated", "20261215;010000")
    (tmp_path / "split.xml").write_bytes(ET.tostring(root))
    select_reports(tmp_path, "split.xml")
    for _ in range(2):
        history = ExecutionHistory(database, adapter, tmp_path, "US/Eastern")
        with pytest.raises(ValueError, match="2026-12-12T05:00.*2026-12-14T05:00"):
            history.read(start, end, end, [], now, {})
        assert report_coverage(database, now)["state"] == "missing"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(*) FROM ibkr_execution_reports").fetchone() == (
            2,
        )

    combined = activity(day="20261211")
    period = combined.find(".//FlexStatement")
    period.set("toDate", "20261214")
    period.set("whenGenerated", "20261215;010000")
    (tmp_path / "period.xml").write_bytes(ET.tostring(combined))
    select_reports(tmp_path, "split.xml", "period.xml")
    assert history.read(start, end, end, [], now, {}) == []
    result = report_coverage(database, now)
    assert result["state"] == "verified"
    assert datetime.fromisoformat(result["at"]) == end


def test_explicit_reports_atomic_and_bound(tmp_path):
    """显式原件签收核对账户、摘要和时区，后一个失败时前一个也不写入。"""
    import hashlib
    from types import SimpleNamespace

    from qrs.brokers.adapters.ibkr.execution_history import ExecutionHistory

    digest = hashlib.sha256(b"DUFIXTURE").hexdigest()[:20]
    adapter = SimpleNamespace(config=SimpleNamespace(account_digest=digest))
    database = tmp_path / "account.sqlite3"
    now = datetime(2026, 12, 16, 12, tzinfo=UTC)
    history = ExecutionHistory(database, adapter, None, "US/Eastern")

    def sample(name, account):
        """生成带真实字节摘要的独立测试报表。"""
        path = tmp_path / name
        path.write_bytes(ET.tostring(activity(account=account)))
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    path, sha = sample("one.xml", "DUFIXTURE")
    other, invalid = sample("other.xml", "DUOTHER")
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE broker_statement_entries(id TEXT, body TEXT)")
        for bad in ("0" * 64, invalid):
            with pytest.raises(ValueError):
                history.ingest_reports({path: sha, other: bad}, now)
            assert not db.execute(
                "SELECT digest FROM ibkr_execution_reports"
            ).fetchall()
        for _ in range(2):
            history.ingest_reports({path: sha}, now)
        assert db.execute("SELECT digest FROM ibkr_execution_reports").fetchall() == [
            (sha,)
        ]
        with pytest.raises(ValueError, match="时区"):
            ExecutionHistory(database, adapter, None, "UTC").ingest_reports(
                {path: sha}, now
            )
        path.write_bytes(b"modified")
        with pytest.raises(ValueError, match="摘要"):
            history.ingest_reports({path: sha}, now)


@pytest.mark.parametrize(
    "defect", ["none", "rate", "amount", "asset", "late", "conflict"]
)
def test_mixed_equity_and_currency_history(tmp_path, defect):
    """八笔股票与一笔现汇跨日归并，费率缺失或金额冲突时整包拒绝。"""
    pytest.importorskip("ibapi")
    from types import SimpleNamespace

    from qrs.brokers.adapters.ibkr.execution_history import ExecutionHistory
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.brokers.adapters.ibkr.native_facts import NativeIbkrFacts

    database = tmp_path / "account.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "CREATE TABLE broker_statement_entries("
            "id TEXT PRIMARY KEY,body TEXT,recorded_at TEXT)"
        )
        db.execute(
            "CREATE TABLE broker_submissions("
            "client_id TEXT PRIMARY KEY,request TEXT,result TEXT)"
        )
    config = IbkrConnectionConfig(
        environment="paper",
        host="localhost",
        port=7497,
        client_id=2,
        account="DUFIXTURE",
    )
    adapter = SimpleNamespace(
        config=config, execution_timezone="UTC", source_symbol=lambda c: c["symbol"]
    )
    session = Mock(output=queue.Queue())
    root = activity()
    ET.SubElement(root.find(".//FlexStatement"), "AccountInformation", currency="USD")
    executions = []
    for n in range(9):
        fx = n == 8
        trade(root, str(n), "143000", "-2.002736862" if fx else "-0.25")
        executions.append(
            dict(
                broker_time="20261209-14:30:00",
                contract=dict(
                    secType="CASH" if fx else "STK",
                    symbol="USD" if fx else "A",
                    currency="HKD" if fx else "USD",
                ),
                quantity=1000 if fx else 1,
                price="7.83665" if fx else "10",
                exec_id=str(n),
                order_id=n + 10,
                client_id=2,
                side="BOT",
                order_ref="original",
            )
        )
    node = root.findall(".//Trade")[-1]
    node.attrib.update(
        assetCategory="CASH",
        symbol="USD.HKD",
        currency="HKD",
        quantity="1000",
        tradePrice="7.83665",
        proceeds="-7836.65",
        fxRateToBase="0.12761",
        settleDateTarget="20261211",
    )
    if defect == "rate":
        del node.attrib["fxRateToBase"]
    elif defect == "amount":
        node.set("ibCommission", "-2.00")
    elif defect == "asset":
        node.set("assetCategory", "FUT")
    elif defect == "conflict":
        node.set("proceeds", "-7836")
    fee = dict(currency="HKD", commission="15.6942")
    session.snapshot.return_value = dict(
        executions=executions, execution_fees={} if defect == "late" else {"8": fee}
    )
    facts = NativeIbkrFacts(session, adapter)
    facts.history = ExecutionHistory(database, adapter, None, "UTC")
    facts.now = lambda: DAY + timedelta(minutes=20)
    end = DAY + timedelta(minutes=10)
    first = facts.statements(DAY, end)
    assert len(first) == (9 if defect == "late" else 10)
    (conversion,) = [x for x in first if x.kind == "conversion"]
    assert (conversion.quantity, conversion.symbol, conversion.cash_amount) == (
        1000,
        "USD.HKD",
        Decimal("-7836.65"),
    )
    path = tmp_path / "report.xml"
    ET.ElementTree(root).write(path)
    select_reports(tmp_path, path.name)
    tomorrow = DAY + timedelta(days=1)

    def reopen():
        """以全新读取器签收已结日，再投递同一笔迟到费用。"""
        history = ExecutionHistory(database, adapter, tmp_path, "UTC")
        return history.read(DAY, end, tomorrow, [], tomorrow, {"8": fee})

    if defect not in {"none", "late"}:
        with pytest.raises(ValueError):
            reopen()
        with closing(sqlite3.connect(database)) as db:
            assert (
                db.execute("SELECT count(*) FROM ibkr_execution_reports").fetchone()[0]
                == 0
            )
        return
    rows = reopen()
    assert rows == reopen() and len(rows) == 18
    assert sum(x.kind == "fill" for x in rows) == 8
    (fx_fee,) = [x for x in rows if x.linked_entry_id == conversion.entry_id]
    # 迟到网关费用也先落盘，报表原始美元与转换依据独立保存。
    assert fx_fee.commission == Decimal("15.6942")
    with closing(sqlite3.connect(database)) as db:
        raw = db.execute(
            "SELECT body FROM execution_sources WHERE identity=? AND "
            "source='ibkr_flex_commission'",
            (fx_fee.entry_id,),
        ).fetchone()[0]
        assert Decimal(json.loads(raw)["commission"]) == Decimal("2.002736862")
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT target FROM ibkr_currency_terms").fetchone() == (
            "2026-12-11",
        )


@pytest.fixture
def paired(tmp_path):
    """构造有原票及独立原生合约的合成账户。"""
    from types import SimpleNamespace

    from qrs.brokers.adapters.ibkr.execution_history import ExecutionHistory
    from qrs.brokers.contracts import BrokerStatementEntry

    cfg = SimpleNamespace(
        account_digest=hashlib.sha256(b"DUFIXTURE").hexdigest()[:20],
        environment="paper",
    )
    broker = SimpleNamespace(config=cfg, source_symbol=lambda r: r["symbol"])
    path = tmp_path / "ledger.sqlite"
    history = ExecutionHistory(path, broker, None, "UTC")
    request = BrokerOrderRequest(
        client_order_id="original",
        symbol="A",
        quantity=1,
        side="buy",
        order_type="market",
    )
    result = BrokerOrderStatus(order_id="2:7", request=request, state="open")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE broker_statement_entries(id PRIMARY KEY, body,recorded_at)"
        )
        db.execute(
            "CREATE TABLE broker_submissions(client_id PRIMARY KEY,request,result)"
        )
        db.execute(
            "INSERT INTO broker_submissions VALUES(?,?,?)",
            ("original", request.model_dump_json(), result.model_dump_json()),
        )
    fill = BrokerStatementEntry(
        entry_id="ibkr-execution:sample.01",
        occurred_at=DAY + timedelta(seconds=13),
        source="ibkr_gateway_execution",
        symbol="A",
        quantity=1,
        kind="fill",
        price=10,
        order_id="2:7",
        cash_amount=-10,
        currency="USD",
        notional=10,
        client_order_id="original",
    )
    root = activity()
    trade(root, "sample.01", "143012", "-0.15000012")
    return history, fill, root, tmp_path


def submit_report(history, root, path):
    """接收显式原件，模拟报告在下一日签收。"""
    path.write_bytes(ET.tostring(root))
    history.ingest_reports(
        {path: hashlib.sha256(path.read_bytes()).hexdigest()}, DAY + timedelta(days=1)
    )


def gateway(history, row, con_id=1):
    """用正式读取接口提交原生逐笔和关联费用。"""
    return history.read(
        DAY,
        DAY + timedelta(minutes=1),
        DAY,
        [row],
        DAY + timedelta(minutes=2),
        {"sample.01": dict(commission="0.15", currency="USD")},
        native={row.entry_id: {"conId": con_id, "reference": "original"}},
    )


@pytest.mark.parametrize("official_first", [True, False])
def test_sources_are_independent_and_window_is_order_invariant(paired, official_first):
    """相同时刻用途和差异窗口互不混用，重复签收后每个来源独立可查。"""
    from qrs.brokers.adapters.ibkr.execution_history import report_coverage

    h, row, root, tmp = paired
    path = tmp / "official.xml"
    if official_first:
        submit_report(h, root, path)
    gateway(h, row)
    if not official_first:
        submit_report(h, root, path)
    h.ingest_reports(
        {path: hashlib.sha256(path.read_bytes()).hexdigest()}, DAY + timedelta(days=2)
    )
    assert len(gateway(h, row)) == 2
    now = DAY + timedelta(days=1)
    assert (
        report_coverage(h.database, now, required_start=DAY - timedelta(days=1))[
            "state"
        ]
        == "missing"
    )
    with closing(sqlite3.connect(h.database)) as db:
        assert db.execute("SELECT count(*) FROM execution_sources").fetchone() == (4,)
        assert db.execute(
            "SELECT count(*) FROM broker_statement_entries"
        ).fetchone() == (2,)
        assert len(h.entries(db, DAY, DAY + timedelta(seconds=14))) == 2
        for left, right in [(DAY, row.occurred_at), (row.occurred_at, now)]:
            with pytest.raises(ValueError, match="边界"):
                h.entries(db, left, right)
        assert h.entries(db, DAY, DAY + timedelta(seconds=12)) == []
    path.write_bytes(b"changed")
    assert report_coverage(h.database, now)["state"] == "blocked"


@pytest.mark.parametrize(
    "change",
    [
        "conid",
        "ibCommission",
        "dateTime",
        "origTradeID",
        "orderReference",
        "multiplier",
        "quantity",
        "omission",
    ],
)
def test_revision_invalidates_only_related_scope(paired, change):
    """认证反证不能沿用旧通过，不能污染无关日期。"""
    h, row, root, tmp = paired
    gateway(h, row)
    submit_report(h, root, tmp / "first.xml")
    edits = dict(
        conid="2",
        ibCommission="-0.150001",
        dateTime="20261209;143013",
        origTradeID="7",
        orderReference="unknown",
        multiplier="2",
        quantity="2",
    )
    if change == "omission":
        root.find(".//Trades").clear()
    else:
        root.find(".//Trade").set(change, edits[change])
    with pytest.raises(ValueError):
        submit_report(h, root, tmp / "revision.xml")
    with closing(sqlite3.connect(h.database)) as db:
        with pytest.raises(ValueError, match="冲突"):
            h.entries(db, DAY, DAY + timedelta(minutes=1))
        assert h.entries(db, DAY + timedelta(days=1), DAY + timedelta(days=2)) == []
        assert db.execute("SELECT COUNT(*) FROM ibkr_execution_reports").fetchone() == (
            1,
        )


def test_bad_history_keeps_gateway_and_blocks_only_known_account(paired):
    """损坏原件不回滚新流水，非登记文件无权进入签收范围。"""
    h, row, _, tmp = paired
    h.directory = tmp
    (tmp / "bad.xml").write_bytes(b"<invalid/>")
    assert h.read(DAY, DAY + timedelta(minutes=1), DAY, [], DAY, {}) == []
    select_reports(tmp, "bad.xml")
    with pytest.raises(ValueError, match="Activity Flex XML"):
        h.read(
            DAY,
            DAY + timedelta(days=1),
            DAY + timedelta(hours=12),
            [row],
            DAY + timedelta(days=1),
            {},
        )
    with closing(sqlite3.connect(h.database)) as db:
        assert db.execute("SELECT id FROM broker_statement_entries").fetchall() == [
            (row.entry_id,)
        ]


@pytest.mark.parametrize("date", ["20261101 01:30:00", "20260308 02:30:00"])
def test_local_clock_never_guesses(date):
    """两个原生入口共同拒绝夏令时的重叠与跳变。"""
    from zoneinfo import ZoneInfo

    from qrs.brokers.adapters.ibkr.execution_evidence import local_time
    from qrs.brokers.adapters.ibkr.ibkr_session import execution_time

    with pytest.raises(ValueError, match="夏令时"):
        execution_time(date + " America/New_York")
    with pytest.raises(ValueError, match="夏令时"):
        local_time(date, "%Y%m%d %H:%M:%S", ZoneInfo("America/New_York"))
    assert execution_time("20261209 09:30:00 America/New_York") == execution_time(
        "20261209-14:30:00"
    )


def test_report_version_uses_content_after_restart(paired):
    """原件内容相同就沿用原记录，内容变化后立即阻断该分区。"""
    from qrs.brokers.accounts import evidence

    history, row, root, tmp = paired
    gateway(history, row)
    path = tmp / "original.xml"
    submit_report(history, root, path)
    end = DAY + timedelta(minutes=1)
    with closing(sqlite3.connect(history.database)) as db:
        with db:
            db.execute("UPDATE execution_checks SET stamp='[99,123,1,2,3]'")
        before = evidence.version(db, DAY, end)
        saved = path.read_bytes()
        copy = tmp / "copy.xml"
        copy.write_bytes(saved)
        copy.replace(path)
        assert evidence.version(db, DAY, end) == before
        submit_report(history, root, path)
        assert evidence.version(db, DAY, end) == before
        path.write_bytes(saved.replace(b"sample.01", b"sample.02"))
        with pytest.raises(evidence.EvidenceChanged, match="原件"):
            evidence.version(db, DAY, end)


def test_order_boundary_revalidates_only_consumed_evidence(paired):
    """相关反证在提交边界前阻断，边界后不重发。"""
    from qrs.brokers.accounts import evidence

    h, row, root, tmp = paired
    gateway(h, row)
    end = DAY + timedelta(minutes=1)
    with closing(sqlite3.connect(h.database)) as db:
        proof = (DAY, end, evidence.version(db, DAY, end))
        later = DAY + timedelta(days=1)
        with db:
            evidence.record(
                db,
                "other",
                later,
                later + timedelta(days=1),
                "conflict",
                "test",
                later,
                None,
            )
    sent = []
    evidence.cross_check(h.database, proof, lambda: sent.append("before"))
    submit_report(h, root, tmp / "accepted.xml")
    with pytest.raises(evidence.EvidenceChanged):
        evidence.cross_check(h.database, proof, lambda: sent.append("stale"))
    assert sent == ["before"]


def test_contract_map_bound_to_committed_inputs(tmp_path):
    """换观察发布后从已签收日包取历史映射。重复使用同一凭证不生成两份证明。"""
    from types import SimpleNamespace

    from qrs.deployment.observation.execution_reconciliation import contract_map
    from qrs.deployment.releases.input_revisions import publish_input_revision

    now = datetime.now(UTC)
    deadline = now + timedelta(hours=1)
    proof = tmp_path / "proof.json"
    account = SimpleNamespace(
        strategy_id="stock", account_digest="test", environment="paper"
    )
    raw = dict(
        session=deadline.date().isoformat(),
        release_id="prior-observation",
        completed_at=now.isoformat(),
        order_submission=False,
        account_digest=account.account_digest,
        environment=account.environment,
        failures=[],
        verified=[
            dict(sec_type="STK", symbol="XYZ", multiplier=1, currency="USD", con_id=27)
        ],
    )
    proof.write_text(json.dumps(raw))
    for source in ("first", "second"):
        publish_input_revision(
            tmp_path / "session-inputs/input-updates",
            strategy_id=account.strategy_id,
            source_revision=source,
            available_at=now,
            symbols=["XYZ"],
            inputs={"broker_instruments": proof},
            publish_before=deadline,
        )
    proof.write_text("{}")
    result = contract_map(tmp_path, account)
    assert len(result) == 1 and result[(raw["session"], "XYZ")][:2] == (27, now)
    account.account_digest = "different"
    with pytest.raises(ValueError, match="账户"):
        contract_map(tmp_path, account)
