"""用两种券商的原生报文驱动同一冻结进程，只替换网络对端。"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Thread
from unittest.mock import Mock

import pytest
from support.broker_fixtures import registered_manifest
from support.paths import BACKEND_ROOT

from qrs.brokers.accounts.control import Handler, Server, call, endpoint
from qrs.brokers.accounts.direct import AccountProfile, DirectAccount
from qrs.brokers.orders.manual import ManualControl
from qrs.config import Settings
from qrs.deployment.definition.manifest import DeploymentManifest
from qrs.deployment.releases.releases import prepare_release
from qrs.deployment.runtime.attached import attach, query, require_account_input

HOOK = '''"""冻结的报价轮询入口，仅向原生组合提交一次已知输入。"""


class Quotes:
    """三根历史预热后使用账户连接给出的当前报价。"""

    def __init__(self, rule):
        """启动时尚未读取行情。"""
        self.done = False

    def bind_inputs(self, resources, now):
        """只保留有限的市场读取能力。"""
        self.resources = resources

    def poll_inputs(self, now):
        """后续持续取价，不重复发信号。"""
        from datetime import timedelta

        quote = self.resources.latest_quote("TEST")
        if self.done:
            return []
        self.done = True
        for i, price in enumerate([94, 97, 95, float(quote.ask)]):
            at = quote.observed_at - timedelta(days=3-i)
            bar = dict(open=price, high=price, low=price, close=price, volume=1000)
            yield dict(event_id=f"tick-{i}",
                       decision=dict(signal_at=at, available_at=at,
                       input_version="v1", features={"bars":{"TEST":bar}}))
'''


def install(tmp_path, monkeypatch):
    """按正式插件协议安装本次测试的行情入口，由发布命令打包。"""
    folder = tmp_path / "plugins"
    package = folder / "quote_probe"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(HOOK)
    info = folder / "quote_probe-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.3\nName: quote-probe\nVersion: 1.0\n"
    )
    (info / "entry_points.txt").write_text(
        "[qrs.deployment_hooks]\nquote_probe = quote_probe:Quotes\n"
    )
    monkeypatch.setenv("QRS_PLUGIN_PATHS", str(folder))
    monkeypatch.syspath_prepend(str(folder))


def alpaca(broker, account_id, sent, holdings):
    """按 REST 原件回送账户、时钟、挂单和按票查询，未知路径失败。"""
    import requests

    orders = {}

    def request(method, url, **kwargs):
        """记录券商最终收到的真实 JSON。"""
        response = requests.Response()
        response.status_code = 200
        if url.endswith("/v2/account"):
            row = dict(
                id=account_id,
                currency="USD",
                cash="1000",
                equity="1000",
                buying_power="1000",
                status="ACTIVE",
                account_blocked=False,
                trading_blocked=False,
                trade_suspended_by_user=False,
            )
        elif url.endswith("/v2/clock"):
            row = {"is_open": True}
        elif url.endswith("/v2/assets/TEST"):
            row = {"class": "us_equity", "status": "active", "tradable": True}
        elif url.endswith("/quotes/latest"):
            row = {"quote": {"bp": 99, "ap": 100, "t": datetime.now(UTC).isoformat()}}
        elif url.endswith("/positions") and holdings:
            row = [
                dict(
                    asset_id="TEST",
                    symbol="TEST",
                    qty=str(holdings["TEST"]),
                    avg_entry_price="100",
                    unrealized_pl="0",
                )
            ]
        elif url.endswith(("/positions", "/activities")):
            row = []
        elif url.endswith("/orders") and method == "POST":
            body = kwargs["json"]
            ticket = str(len(sent) + 1)
            sent.append((body["client_order_id"], float(body["qty"]), body["side"]))
            orders[ticket] = row = dict(
                **body,
                id=ticket,
                status="new",
                submitted_at=datetime.now(UTC).isoformat(),
                filled_qty="0",
                filled_avg_price=None,
            )
        elif url.endswith("/orders:by_client_order_id"):
            assert method == "GET"
            original = kwargs["params"]["client_order_id"]
            (row,) = [o for o in orders.values() if o["client_order_id"] == original]
        elif url.endswith("/orders"):
            row = [r for r in orders.values() if r["status"] == "new"]
        elif "/orders/" in url:
            row = orders[url.split("/")[-1]]
            if method == "DELETE":
                row["status"] = "canceled"
                response.status_code = 204
                row = None
        else:
            raise AssertionError((method, url))
        response._content = json.dumps(row).encode()
        return response

    broker.session.request = request


def ibkr(broker, account_id, sent, holdings):
    """保留原执行器和提交、原票、行情与持仓校验，回送原生会话快照。"""
    from ibapi.contract import Contract

    from qrs.data.instruments.subscription import InstrumentSubscription

    s = broker.session
    instrument = InstrumentSubscription(
        instrument_id="TEST.SMART", con_id=123, symbol="TEST"
    )
    contract = Contract()
    contract.conId, contract.symbol = 123, "TEST"
    s.qualify = Mock(return_value=(instrument, contract, [(0, 0.01)]))
    s.client = Mock()
    s.client.isConnected.return_value = True
    s.clientid, s.account, s.orderid = 17, account_id, 40
    s.cash_balances = Mock(return_value=({"USD": 1000}, {"USD": 1000}))
    broker.statement_source = lambda start, end: []
    orders = {}

    def start():
        """正式会话在关闭后不能复用。"""
        assert not s.closing and not getattr(s, "started", False)
        s.started = True

    def subscribe(request, contract, data_type):
        """本地成对到达的实时买卖报价。"""
        s.quotes[request] = dict(
            data_type=data_type,
            prices={
                str(i): dict(price=98 + i, received_at=datetime.now(UTC).isoformat())
                for i in (1, 2)
            },
        )

    def snapshot():
        """按客户号、账户和查询代返回完整事实。"""
        s.execution_request += 1
        now = datetime.now(UTC).isoformat()
        return dict(
            account_digest=broker.config.account_digest,
            environment="paper",
            client_id=17,
            execution_request=s.execution_request,
            started_at=now,
            completed_at=now,
            account=dict(currency="USD", equity=1000, available_funds=1000),
            account_values={"TotalCashValue:USD": 1000},
            positions=[
                dict(
                    contract=dict(conId=123, symbol="TEST", currency="USD"),
                    average_cost=100,
                    quantity=holdings["TEST"],
                )
            ]
            if holdings
            else [],
            portfolio=[
                dict(
                    contract=dict(conId=123, symbol="TEST", currency="USD"),
                    quantity=holdings["TEST"],
                    market_price=100,
                    market_value=200,
                    received_at=now,
                    unrealized_pnl=0,
                )
            ]
            if holdings
            else [],
            open_orders=list(orders.values()),
        )

    def place(ticket, contract, order):
        """券商确认原客户引用，分配永久号。"""
        assert order.account == account_id and contract.conId == 123
        sent.append((order.orderRef, float(order.totalQuantity), order.action.lower()))
        orders[ticket] = dict(
            contract=dict(symbol="TEST", conId=123, currency="USD"),
            client_id=17,
            order_id=ticket,
            order_ref=order.orderRef,
            intent_id=order.orderRef,
            action=order.action,
            quantity=float(order.totalQuantity),
            remaining_quantity=float(order.totalQuantity),
            limit_price=order.lmtPrice,
            stop_price=None,
            order_type=order.orderType,
            time_in_force=order.tif,
            perm_id=ticket + 1000,
            status="Submitted",
        )
        s.terms[ticket] = orders[ticket]
        s.statuses[ticket] = "Submitted"

    def cancel(ticket, request):
        """原票确认后保留撤单状态。"""
        orders.pop(ticket)
        s.statuses[ticket] = "Cancelled"

    s.start, s.snapshot, s.subscribe = start, snapshot, subscribe
    s.client.placeOrder.side_effect = place
    s.client.cancelOrder.side_effect = cancel


@pytest.mark.parametrize("kind", ["ibkr", "alpaca"])
def test_continuous_account(tmp_path, monkeypatch, kind):
    """真实冻结、持续读价、自动挂单、人工插入、原票撤控和断开后独立查询。"""
    pytest.importorskip("vnpy_sqlite")
    if kind == "ibkr":
        pytest.importorskip("vnpy_ib")
    install(tmp_path, monkeypatch)
    account_id = "DU" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    local, m = registered_manifest(tmp_path, account_id=account_id)
    settings = Settings(BACKEND_ROOT, local.storage_root)
    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=5)
    monkeypatch.setenv("TEST_KEY", "offline")
    monkeypatch.setenv("TEST_SECRET", "offline")
    broker = dict(
        kind=kind,
        environment_variables=dict(api_key="TEST_KEY", api_secret="TEST_SECRET"),
    )
    if kind == "ibkr":
        broker = dict(
            kind=kind,
            parameters=dict(
                config=dict(
                    account=account_id,
                    environment="paper",
                    host="127.0.0.1",
                    port=39347,
                    client_id=17,
                ),
                execution_timezone="UTC",
            ),
        )
    m = DeploymentManifest.model_validate(
        dict(
            m.model_dump(),
            broker=broker,
            risk_limits=dict(
                max_order_notional=500,
                require_currency_cash=True,
                require_settled_cash=kind == "ibkr",
                payment_fee_buffer=5,
            ),
            symbols=["TEST"],
            execution_policy=dict(
                allow_order_submission=True, authorization_expires_at=deadline
            ),
            observation=dict(poll_seconds=1),
            deployment_hook="quote_probe",
            strategy_parameters=dict(
                capital=1000,
                gross_exposure=0.25,
                momentum_window=2,
                volatility_window=3,
                trend_window=2,
                rebalance_interval=1,
            ),
        )
    )
    require_account_input(m, continuous=True)
    with pytest.raises(PermissionError):
        require_account_input(m, continuous=False)
    for change in (
        dict(environment="live"),
        dict(deployment_hook=None),
        dict(observation_only=True),
        dict(
            execution_policy=m.execution_policy.model_copy(
                update=dict(authorization_expires_at=None)
            )
        ),
        dict(
            execution_policy=m.execution_policy.model_copy(
                update=dict(session_scoped=True)
            )
        ),
    ):
        with pytest.raises(PermissionError):
            require_account_input(m.model_copy(update=change), continuous=True)
    path = tmp_path / "manifest.json"
    path.write_text(m.model_dump_json())
    release = prepare_release(settings, path, tmp_path / "release")
    account = DirectAccount(
        settings,
        AccountProfile(
            environment="paper",
            operator="test",
            writable=True,
            account_digest=m.account_digest,
            history_start=now - timedelta(minutes=1),
            expires_at=deadline,
            quantity_limit=10,
            symbols=m.symbols,
            risk_limits=m.risk_limits,
            broker=m.broker,
        ),
    )
    sent, holdings = [], {}
    (ibkr if kind == "ibkr" else alpaca)(account.broker, account_id, sent, holdings)
    key = "paper-" + m.account_digest
    address = endpoint(key)

    def request(action, **args):
        """由独立控制口请求，不向策略进程递送人工命令。"""
        if "id" in args:
            args["deadline"] = deadline.isoformat()
        reply = call(key, dict(action=action, **args))
        assert reply["ok"], reply
        return reply["result"]

    with account.connected(claim=True), Server(address, Handler) as server:
        server.control = ManualControl(account)
        server.attach = attach
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        worker = None
        try:
            request("enable", id="arm", sequence=request("status")["sequence"])
            env = dict(
                os.environ,
                PYTHONPATH=str(BACKEND_ROOT / "src"),
                QRS_STORAGE_ROOT=str(settings.storage_root),
                QRS_RUNTIME_ROOT=str(tmp_path / "runtime"),
                OPENBLAS_NUM_THREADS="1",
            )
            worker = subprocess.Popen(
                [
                    sys.executable,
                    "-P",
                    "-m",
                    "qrs.cli.app",
                    "deployment",
                    "run-release",
                    release["directory"],
                    release["sha256"],
                    "--confirm",
                    "--via-account",
                    "--continuous",
                ],
                env=env,
                cwd=tmp_path,
                stdin=subprocess.DEVNULL,
            )
            until = time.monotonic() + 40
            while not sent:
                assert worker.poll() is None and time.monotonic() < until
                time.sleep(0.05)
            assert sent[0][1:] == (2, "buy")
            link = server.control.link
            with server.control.mutex:
                quote = account.broker.latest_quote("TEST")
                with pytest.raises(PermissionError, match="本地模拟"):
                    query(
                        link,
                        dict(
                            action="simulation",
                            symbol="TEST",
                            quote=quote.model_dump(mode="json"),
                        ),
                    )
                with monkeypatch.context() as stale:
                    stale.setattr(
                        account.broker,
                        "latest_quote",
                        lambda _: quote.model_copy(
                            update={"observed_at": now - timedelta(days=1)}
                        ),
                    )
                    with pytest.raises(ValueError, match="stale_quote"):
                        query(link, dict(action="quote", symbol="TEST"))
                snap = account.broker.account_snapshot().model_copy(
                    update={"account_id": "wrong"}
                )
                with pytest.raises(PermissionError, match="identity_mismatch"):
                    link.session.check_order(None, snapshot=snap)
            manual = request("buy", id="buy", symbol="TEST", quantity=1, price=90)
            assert (
                request("buy", id="buy", symbol="TEST", quantity=1, price=90) == manual
            )
            assert sent[1] == (manual["current_client"], 1, "buy")
            assert len(request("inventory")["orders"]) == 2
            with closing(
                sqlite3.connect(account.database.as_uri() + "?mode=ro", uri=True)
            ) as db:
                plans = {
                    key: json.loads(raw)["payment"]
                    for key, raw in db.execute(
                        "SELECT client_id,body FROM broker_risk_receipts"
                    )
                }
            auto, human = (plans[key] for key, _, _ in sent)
            assert (
                auto["source"]
                == human["source"]
                == ("settled_cash" if kind == "ibkr" else "currency_cash")
            )
            assert auto["path"] == human["path"] == "direct"
            assert (
                Decimal(auto["required"])
                == Decimal(human["reservations"][sent[0][0]])
                == 205
            )
            assert (
                Decimal(human["available"]) == 795 and Decimal(human["required"]) == 105
            )

            paused = request("pause", id="pause")
            assert paused["paused"] and not paused["uncontrolled"]
            assert len(request("inventory")["orders"]) == 1
            worker.terminate()
            assert worker.wait(20) == 0
            assert request("order", client=manual["current_client"])["state"] == "open"
            assert (
                request("cancel", id="cancel", target=manual["current_client"])["state"]
                == "canceled"
            )
            assert request("inventory")["orders"] == [] and len(sent) == 2
            assert not request("status")["halted"]
            # 新增一份外部已持有的净多头，停单后仅允许受限卖出。
            holdings["TEST"] = 2
            assert request("inventory")["positions"] == {"TEST": "2"}
            assert request("halt", id="veto")["halted"]
            sale = request("sell", id="reduce", symbol="TEST", quantity=1, price=101)
            assert sale["orders"][0]["request"]["reduce_only"] and sent[2][1:] == (
                1,
                "sell",
            )
            rejected = call(
                key,
                dict(
                    action="sell",
                    id="reverse",
                    symbol="TEST",
                    quantity=2,
                    price=101,
                    deadline=deadline.isoformat(),
                ),
            )
            assert not rejected["ok"] and len(sent) == 3
            assert (
                request("cancel", id="cancel-sale", target=sale["current_client"])[
                    "state"
                ]
                == "canceled"
            )
            assert request("status")["halted"] and request("inventory")["orders"] == []
            submit = account.broker.submit_checked

            def lose_response(*args, **kwargs):
                """对端接受后断开，账户必须保留原身份。"""
                submit(*args, **kwargs)
                raise TimeoutError("reply lost")

            monkeypatch.setattr(account.broker, "submit_checked", lose_response)
            lost = dict(id="lost", symbol="TEST", quantity=1, price=101)
            failed = call(
                key, dict(action="sell", deadline=deadline.isoformat(), **lost)
            )
            assert not failed["ok"] and len(sent) == 4
            receipt = request("receipt", id="lost")
            assert receipt["state"] == "incomplete"
            original = receipt["current_client"]
            assert request("order", client=original)["state"] == "open"
            recovered = request("sell", **lost)
            assert recovered["phase"] == "reconciled" and len(sent) == 4
            assert (
                request("cancel", id="cancel-lost", target=original)["state"]
                == "canceled"
            )
            assert not request("inventory")["orders"] and request("status")["halted"]
            account.require_known_outcomes()
            (tmp_path / "protocol.json").write_text(
                json.dumps(
                    dict(
                        kind=kind,
                        received=sent,
                        manual=manual,
                        recovered=recovered,
                        release=release["sha256"],
                    )
                )
            )
        finally:
            if worker and worker.poll() is None:
                worker.kill()
                worker.wait(10)
            server.shutdown()
            thread.join(5)
            os.unlink(address)
