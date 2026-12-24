"""同一隔离账户在两个交易日重建 IBKR 适配器，核对原生执行、离线成交和费用。"""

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
        with pytest.raises(ValueError, match=why):
            second.fetch_statement_entries(since, end)
    root = activity()
    trade(root, "exec1", "143000", "-0.15")
    trade(root, "exec2", "163000", "-0.17", "12")
    report.write_bytes(ET.tostring(root))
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
    report.unlink()
    assert connect([]).fetch_statement_entries(since, end) == rows
    with pytest.raises(ValueError, match="缺少权威覆盖"):
        second.fetch_statement_entries(since - timedelta(days=1), end)
    # 新的同身份费用若冲突，整次写入失败，原事实仍可读取。
    second.session.output.put(
        ("broker_fee", dict(exec_id="exec2", commission=0.99, currency="USD"))
    )
    with pytest.raises(ValueError, match="冲突"):
        second.fetch_statement_entries(since, end)
    assert connect([]).fetch_statement_entries(since, end) == rows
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
    assert fx_fee.commission == (
        Decimal("2.002736862") if defect == "late" else Decimal("15.6942")
    )
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT target FROM ibkr_currency_terms").fetchone() == (
            "2026-12-11",
        )
