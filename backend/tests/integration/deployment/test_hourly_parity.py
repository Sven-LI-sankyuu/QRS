"""从公开工作区冻结相同规则。经唯一账户进程对照三种原生协议和历史引擎。"""

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Thread

import pytest
from support.equity_venues import alpaca, ibkr
from support.hourly.run import CLOSES, PARAMS, START, history, initialize, specification
from support.hourly.venue import Venue
from support.mt5_bridge import TOKEN
from support.paths import BACKEND_ROOT

from qrs.brokers.accounts.control import Handler, Server, call, endpoint
from qrs.brokers.accounts.direct import AccountProfile, DirectAccount
from qrs.brokers.adapters.mt5.bridge_server import BridgeBackend, create_server
from qrs.brokers.orders.manual import ManualControl
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.manifest import DeploymentManifest
from qrs.deployment.releases.releases import prepare_release
from qrs.deployment.runtime.attached import attach
from qrs.io import sha256_file, write_json


@contextmanager
def serving(server):
    """每个回环服务独立监听，失败也回收。"""
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


class Lane:
    """一套独立账户和发布，所有查询按实账、原票和发布日志回读。"""

    def __init__(
        self, stack, settings, kind, root, *, units=1, hedging=False, rank=False
    ):
        """启动正式账户控制口。仅原生协议的对端使用模拟数据。"""
        self.settings, self.kind, self.root = settings, kind, root
        self.venue = venue = Venue()
        self.worker = None
        stack.callback(self.close)
        self.sent = []
        account_id = "DU" + hashlib.sha256(str(root).encode()).hexdigest()[:12]
        if kind == "mt5":
            venue.mode = 2 if hedging else 0
            venue.server = "Mock-" + account_id
            bridge = BridgeBackend(
                venue, 71, venue.login, True, expected_server=venue.server
            )
            server = stack.enter_context(serving(create_server(bridge, TOKEN)))
            account_id = bridge.identity
            broker = dict(
                kind=kind,
                parameters=dict(
                    bridge_url=f"http://127.0.0.1:{server.server_port}",
                    login=venue.login,
                    expected_server=venue.server,
                    magic=71,
                    contract=dict(
                        specification(True),
                        account_mode="hedging" if hedging else "netting",
                    ),
                ),
                environment_variables=dict(token="PARITY_TOKEN"),
            )
        elif kind == "paper_sim":
            broker = dict(
                kind=kind,
                parameters=dict(
                    database=str(root / "paper.sqlite3"),
                    account_id=account_id,
                    initial_cash="1000",
                    symbols={"TEST": specification(False)},
                ),
            )
        elif kind == "ibkr":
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
        else:
            broker = dict(
                kind=kind,
                environment_variables=dict(
                    api_key="PARITY_KEY", api_secret="PARITY_SECRET"
                ),
            )
        now = datetime.now(UTC)
        self.deadline = deadline = now + timedelta(minutes=10)
        digest = hashlib.sha256(account_id.encode()).hexdigest()[:20]
        registry = Deployments(settings)
        strategy = "multi_factor_rank" if rank else "hourly_units"
        self.dep = dep = ("rank-" if rank else "hourly-") + kind
        registry.create(
            Deployment(
                deployment_id=dep,
                name=dep,
                strategy_id=strategy,
                environment="paper",
                account_digest=digest,
                currency="USD",
                started_at=now,
                baseline_at=now,
            )
        )
        registry.transition(dep, "active", "隔离协议回放")
        m = DeploymentManifest(
            deployment_id=dep,
            release_id="sample",
            account_digest=digest,
            broker=broker,
            strategy_id=strategy,
            strategy_parameters=dict(
                capital=1000,
                gross_exposure=0.25,
                momentum_window=2,
                volatility_window=3,
                trend_window=2,
                rebalance_interval=1,
                exit_date="2026-12-11",
            )
            if rank
            else dict(PARAMS, units=units),
            symbols=["TEST"],
            deployment_hook=None if kind == "paper_sim" else "hourly_probe",
            execution_policy=dict(
                allow_order_submission=True, authorization_expires_at=deadline
            ),
            observation_only=False,
            observation=dict(poll_seconds=1),
            risk_limits=dict(
                max_order_notional=500,
                require_currency_cash=kind != "mt5",
                require_settled_cash=kind == "ibkr",
            ),
        )
        path = root / "deployment.json"
        root.mkdir()
        path.write_text(m.model_dump_json())
        self.release = prepare_release(settings, path, root / "release")
        self.account = account = DirectAccount(
            settings,
            AccountProfile(
                environment="paper",
                operator="offline",
                writable=True,
                account_digest=digest,
                history_start=now - timedelta(seconds=1),
                expires_at=deadline,
                quantity_limit=10,
                symbols=m.symbols,
                risk_limits=m.risk_limits,
                broker=m.broker,
            ),
        )
        if kind not in {"mt5", "paper_sim"}:
            (ibkr if kind == "ibkr" else alpaca)(
                account.broker, account_id, self.sent, venue.holdings, venue
            )
        self.key = "paper-" + digest
        self.owner = stack.enter_context(ExitStack())
        self.owner.enter_context(account.connected(claim=True))
        address = endpoint(self.key)
        server = Server(address, Handler)
        stack.callback(os.unlink, address)
        server.control = ManualControl(account)
        server.attach = attach
        self.server = stack.enter_context(serving(server))
        self.request("enable", id="enable", sequence=self.request("status")["sequence"])
        stack.callback(self.close)

    def request(self, action, **params):
        """同一控制口处理人工指令与查询。"""
        if "id" in params:
            params["deadline"] = self.deadline.isoformat()
        reply = call(self.key, dict(action=action, **params))
        assert reply["ok"], reply
        return reply["result"]

    def start(self):
        """由正式命令启动冻结子进程。"""
        local = self.kind == "paper_sim"
        with (self.root / "worker.log").open("ab") as log:
            self.worker = subprocess.Popen(
                [
                    sys.executable,
                    "-P",
                    "-m",
                    "qrs.cli.app",
                    "deployment",
                    "run-release",
                    self.release["directory"],
                    self.release["sha256"],
                    "--confirm",
                    "--via-account",
                    *(() if local else ("--continuous",)),
                ],
                env=dict(
                    os.environ,
                    PYTHONPATH=str(BACKEND_ROOT / "src"),
                    OPENBLAS_NUM_THREADS="1",
                ),
                cwd=self.root,
                stdin=subprocess.PIPE if local else subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )

    def wait(self, count):
        """等到检查点内收到真实成交，返回持久规则状态。"""
        until = time.monotonic() + 90
        while self.worker.poll() is None and time.monotonic() < until:
            link = getattr(self.server.control, "link", None)
            if link and (
                self.kind == "paper_sim"
                or len(self.venue.deals or self.venue.executions) >= count
            ):
                from qrs.storage.event_journal import EventJournal

                db = link.journal
                journal = self.journal = EventJournal(
                    db.config, db.run_directory, readonly=True
                )
                checkpoint = journal.latest_payload("vnpy_checkpoint") or {}
                state = checkpoint.get("variables", {}).get("rule_state")
                if state and len(state["fills"]) == count and not state["pending"]:
                    return state
            time.sleep(0.1)
        raise AssertionError((self.root / "worker.log").read_text()[-3000:])

    def close(self):
        """正常结束并核对进程结果。"""
        if self.worker is not None:
            if self.worker.poll() is None:
                if self.worker.stdin:
                    self.worker.stdin.close()
                else:
                    self.worker.terminate()
            rc = self.worker.wait(20)
            self.worker = None
            assert rc == 0, (self.root / "worker.log").read_text()[-3000:]


def setup(root, monkeypatch, *, rank=False):
    """隔离登记目录和凭据引用，测试不接触真实账户。"""
    for key, value in dict(
        PARITY_TOKEN=TOKEN, PARITY_KEY="offline", PARITY_SECRET="offline"
    ).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("QRS_WORKSPACE", str(root))
    for name in ("QRS_STORAGE_ROOT", "QRS_RUNTIME_ROOT"):
        monkeypatch.setenv(name, str(root))
    return initialize(root, rank=rank)


@pytest.mark.parametrize("kind", ["mt5", "ibkr", "alpaca"])
def test_registered_round_trip(tmp_path, monkeypatch, kind):
    """退出前重启，原始价格经本代策略重新计算，不能重发首单。"""
    root = tmp_path / "workspace"
    settings = setup(root, monkeypatch)
    with ExitStack() as stack:
        lane = Lane(stack, settings, kind, tmp_path / kind)
        lane.start()
        first = lane.wait(1)
        qty = Decimal(".01") if kind == "mt5" else Decimal(1)
        assert Decimal(first["quantity"]) == qty
        lane.close()
        lane.account.require_known_outcomes()
        assert Decimal(lane.request("inventory")["positions"]["TEST"]) == qty
        Deployments(settings).transition(lane.dep, "active", "核清后重新启用")
        lane.start()
        state = lane.wait(3)
        assert [Decimal(x[1]) for x in state["fills"]] == [qty, -qty, qty]
        assert [row[3] for row in state["observations"]] == [0, 1, 1, 0, 0, 0, 1]
        lane.close()
        snap, positions, orders = lane.account.inventory()
        assert not orders and positions[0].quantity == qty and snap.equity == 1000
        assert snap.cash == (1000 if kind == "mt5" else 900)
        if kind == "mt5":
            assert lane.venue.sent[1]["position"] == 1
        for fill in state["fills"]:
            assert Decimal(fill[2]) == 100
        trace = dict(
            implementation=implementation(lane),
            release=lane.release["sha256"],
            state=state,
            inputs=[
                e.payload
                for e in lane.journal.iter_kind_events({"deployment_input"})
                if e.payload.get("decision")
            ],
            submissions=[
                e.payload for e in lane.journal.iter_kind_events({"vnpy_submission"})
            ],
            orders=lane.venue.sent or lane.sent,
            executions=lane.venue.deals or lane.venue.executions,
        )
        assert len(trace["orders"]) == len(trace["executions"]) == 3
        verify(state, kind)
        write_json(tmp_path / "trace.json", trace)
        write_json(tmp_path / "ledger.json", audit(trace, kind))
        print(kind, trace["implementation"], trace["orders"], state["observations"])


def test_frozen_backtests(tmp_path, monkeypatch):
    """在同一工作区正式登记两种数量口径。"""
    root = tmp_path / "workspace"
    settings = setup(root, monkeypatch)
    for lot in (False, True):
        import pandas as pd

        path = history(root, settings, lot)
        end = json.loads(
            pd.read_parquet(path / "account_events.parquet").iloc[-1].state
        )
        verify(end, "history", multiplier=100 if lot else 1)
        if lot:
            with pytest.raises(AssertionError, match="标的单位") as issue:
                verify(end, "history", multiplier=10)
            print(str(issue.value).splitlines()[0])
            end["observations"][1][6] = end["observations"][1][0]
            with pytest.raises(AssertionError, match="激活") as issue:
                verify(end, "history", multiplier=100)
            print(str(issue.value).splitlines()[0])


def implementation(lane):
    """从发布目录独立核对已冻结的源文件。"""
    (source,) = (lane.root / "release").rglob("hourly_units.py")
    from support.hourly.run import SOURCE

    assert sha256_file(source) == sha256_file(SOURCE / "strategy.py")
    return sha256_file(source)


def verify(state, kind, *, multiplier=None):
    """按手算快慢线分子、经济量、现金和目标依次报告首个差异。"""
    size = multiplier or (100 if kind == "mt5" else 1)
    rows = state["observations"]
    assert len(rows) == 7
    expected = [
        (300, 800, 0, 0),
        (301, 801, 1, 0),
        (301, 801, 1, 1),
        (297, 797, 0, 1),
        (292, 793, 0, 0),
        (296, 797, 0, 0),
        (304, 801, 1, 0),
    ]
    for i, (row, (fast, slow, target, held)) in enumerate(
        zip(rows, expected, strict=True)
    ):
        at = datetime(2026, 12, 8, 23, tzinfo=UTC) + timedelta(hours=i)
        available = datetime.fromisoformat(row[7])
        assert datetime.fromisoformat(row[6]) == available + timedelta(seconds=1), (
            f"首个差异 {at} 激活"
        )
        assert datetime.fromisoformat(row[8]) == available + timedelta(minutes=2)
        if kind == "history":
            assert datetime.fromisoformat(row[6]) == at + timedelta(seconds=1), (
                f"首个差异 {at} 激活"
            )
        actual = [
            datetime.fromisoformat(row[0]),
            Decimal(row[1]),
            Decimal(row[2]),
            row[3],
            Decimal(row[4]) * size,
            Decimal(row[5]),
        ]
        values = [
            at,
            Decimal(fast) / 3,
            Decimal(slow) / 8,
            target,
            held,
            1000 if kind == "mt5" else 1000 - 100 * held,
        ]
        for name, a, b in zip(
            ["时刻", "快线", "慢线", "目标", "标的单位", "现金"],
            actual,
            values,
            strict=True,
        ):
            assert a == b, f"首个差异 {at} {name} {a} != {b}"


@pytest.mark.parametrize(
    "fault,healthy",
    [("ibkr", "alpaca"), ("alpaca", "ibkr"), ("mt5", "alpaca"), ("alpaca", "mt5")],
)
def test_parallel_halt(tmp_path, monkeypatch, fault, healthy):
    """同方向并发开仓后只停一户。另一户继续按无故障手算基准退出和开仓。"""
    settings = setup(tmp_path / "workspace", monkeypatch)
    with ExitStack() as stack:
        a, b = [Lane(stack, settings, k, tmp_path / k) for k in (fault, healthy)]
        assert a.key != b.key and a.account.database != b.account.database
        assert implementation(a) == implementation(b)
        a.start()
        b.start()
        first = a.wait(1)
        assert a.request("halt", id="halt")["halted"]
        state = b.wait(3)
        assert not b.request("status")["halted"]
        assert a.request("status")["halted"]
        assert len(a.venue.sent or a.sent) == 1
        assert len(b.venue.sent or b.sent) == 3
        verify(state, healthy)
        write_json(
            tmp_path / "parallel.json",
            dict(halted=fault, first=first, healthy=healthy, completed=state),
        )
        a.close()
        b.close()
        for lane in (a, b):
            lane.account.require_known_outcomes()
            snap, positions, orders = lane.account.inventory()
            assert not orders and len(positions) == 1 and snap.equity == 1000


def test_local_simulation(tmp_path, monkeypatch):
    """标准输入只送已收盘柱与独立报价，逐笔核对本地模拟账本。"""
    settings = setup(tmp_path / "workspace", monkeypatch)
    with ExitStack() as stack:
        lane = Lane(stack, settings, "paper_sim", tmp_path / "local")
        lane.start()
        for i, price in enumerate(CLOSES):
            at = START + timedelta(hours=i)
            now = datetime.now(UTC)
            decision = dict(
                signal_at=at,
                available_at=now,
                input_version=f"hour-{i}",
                features=dict(
                    symbol="TEST",
                    opened=at - timedelta(hours=1),
                    closed=at,
                    interval="1h",
                    close=price,
                ),
            )
            for tick in range(2):
                event = dict(
                    event_id=f"{i}-{tick}",
                    decision=None if tick else decision,
                    quotes=[
                        dict(
                            symbol="TEST",
                            bid=100,
                            ask=100,
                            observed_at=datetime.now(UTC),
                        )
                    ],
                )
                lane.worker.stdin.write(
                    (json.dumps(event, default=datetime.isoformat) + "\n").encode()
                )
                lane.worker.stdin.flush()
                if tick == 0 and i in (8, 10, 13):
                    time.sleep(1.1)
        state = lane.wait(3)
        verify(state, "paper_sim")
        lane.close()
        assert lane.request("inventory")["positions"] == {"TEST": "1"}
        assert lane.account.inventory()[0].cash == 900


@pytest.mark.parametrize("hedging", [False, True])
def test_ticket_trim(tmp_path, monkeypatch, hedging):
    """按实际开仓票号减一档，再清余量。账户停单在两次操作间保持。"""
    settings = setup(tmp_path / "workspace", monkeypatch)
    with ExitStack() as stack:
        lane = Lane(stack, settings, "mt5", tmp_path / "mt5", units=3, hedging=hedging)
        lane.start()
        state = lane.wait(1)
        assert Decimal(state["quantity"]) == Decimal(".03")
        lane.request("halt", id="stop")
        lane.close()
        get_positions = lane.venue.positions_get
        snapshots = 0

        def reprice(**filters):
            """每次查询的浮盈不同，仓位归属、成本和手数保持不变。"""
            nonlocal snapshots
            snapshots += 1
            return [dict(p, profit=snapshots / 100) for p in get_positions(**filters)]

        monkeypatch.setattr(lane.venue, "positions_get", reprice)
        for i, amount in enumerate((".01", ".02")):
            fields = dict(
                id=f"trim-{i}", symbol="TEST", quantity=amount, position_id="1"
            )
            out = lane.request("sell", **fields)
            assert out["state"] == "filled", out
            assert lane.request("sell", **fields) == out
            assert lane.request("status")["halted"]
            snap, positions, orders = lane.account.inventory()
            assert not orders and snap.equity == 1000
            assert snap.available_funds == (980 if i == 0 else 1000)
            assert [p.quantity for p in positions] == (
                [Decimal(".02")] if i == 0 else []
            )
        assert [r.get("position") for r in lane.venue.sent] == [None, 1, 1]


def test_receipt_loss(tmp_path, monkeypatch):
    """模拟原票成交后丢失 HTTP 回执，重建账户后先遇空查询，再核对同一票。"""
    import requests

    from qrs.brokers.contracts import BrokerOrderRequest

    settings = setup(tmp_path / "workspace", monkeypatch)
    with ExitStack() as stack:
        lane = Lane(stack, settings, "mt5", tmp_path / "mt5")
        lane.start()
        lane.wait(1)
        lane.request("halt", id="stop")
        lane.close()
        account = lane.account
        send = account.broker.session.request
        request = BrokerOrderRequest(
            client_order_id="manual-trim",
            symbol="TEST",
            position_id="1",
            side="sell",
            quantity=".01",
            order_type="market",
            reduce_only=True,
            submit_before=lane.deadline,
        )

        def lost(method, *args, **kwargs):
            """桥接已经返回成功，客户端在收包前断开。"""
            res = send(method, *args, **kwargs)
            if method == "POST":
                assert res.status_code == 200
                raise requests.Timeout()
            return res

        monkeypatch.setattr(account.broker.session, "request", lost)
        # 先核实普通策略不能借只减仓标签越过停单，再按人工指令原件模拟回执丢失。
        import sqlite3
        from contextlib import closing

        with pytest.raises(PermissionError, match="kill_switch_halted"):
            account.submit_order(request, allow_halted_reduction=True)
        assert len(lane.venue.sent) == 1
        with closing(sqlite3.connect(account.database)) as db, db:
            db.execute(
                "INSERT INTO broker_manual_actions VALUES (?,?,?,?)",
                (
                    request.client_order_id,
                    "trim",
                    account.clock.now().isoformat(),
                    request.model_dump_json(),
                ),
            )
        with pytest.raises(ConnectionError):
            account.submit_order(
                request, allow_halted_reduction=True, withdrawn=lambda: False
            )
        assert len(lane.venue.sent) == 2 and not lane.venue.positions
        lane.owner.close()
        recovered = DirectAccount(settings, account.manifest)
        client = request.client_order_id
        with recovered.connected():
            assert recovered.submission_phase(client) == "unknown"
            order = lane.venue.history.pop()
            with pytest.raises(ValueError, match="未知"):
                recovered.reconcile_submission(client)
            with pytest.raises(PermissionError, match="unknown"):
                recovered.submit_order(request, allow_halted_reduction=True)
            lane.venue.history.append(order)
            receipt = recovered.reconcile_submission(client)
            assert receipt.order_id == "2" and receipt.state == "filled"
            assert (
                recovered.submit_order(request) == receipt and len(lane.venue.sent) == 2
            )
            assert recovered.kill_switch.status().state == "halted"


def audit(trace, kind):
    """仅按外部原单、成交和零费用条款记账，逐次对照账户检查点与实际限时动作。"""
    ledger = []
    balance = Decimal(1000)
    quantity = Decimal(0)
    assert len(trace["inputs"]) == 14
    observations = trace["state"]["observations"]
    seen = set()
    for index, (submission, order, fill, reported, signal) in enumerate(
        zip(
            trace["submissions"],
            trace["orders"],
            trace["executions"],
            trace["state"]["fills"],
            (1, 3, 6),
            strict=True,
        )
    ):
        req = submission["request"]
        row = observations[signal]
        client = req["client_order_id"]
        assert submission["decision_id"] and submission["client_id"] == client
        assert (
            datetime.fromisoformat(row[6])
            <= datetime.fromisoformat(submission["at"])
            < datetime.fromisoformat(row[8])
        )
        assert datetime.fromisoformat(req["submit_before"]) == datetime.fromisoformat(
            row[8]
        )
        assert req["side"] == ("sell" if index == 1 else "buy")
        price = Decimal(str(fill["price"]))
        assert price == Decimal(reported[2])
        if kind == "mt5":
            assert (
                order["comment"] == client == fill["comment"]
                and order["type"] == fill["type"]
            )
            assert fill["order"] == index + 1
            ticket, identity = fill["order"], fill["ticket"]
            signed = Decimal(str(fill["volume"])) * (1 if fill["type"] == 0 else -1)
            balance += sum(
                Decimal(str(fill[k])) for k in ("profit", "commission", "fee", "swap")
            )
            size = 100
        else:
            assert order[0] == client and order[2] == req["side"]
            ticket = fill["order_id"]
            if kind == "ibkr":
                assert fill["order_ref"] == client
                identity = fill["exec_id"]
                signed = Decimal(str(fill["quantity"])) * (
                    1 if fill["side"] == "BOT" else -1
                )
            else:
                assert ticket == str(index + 1)
                identity = fill["id"]
                signed = Decimal(fill["qty"]) * (1 if fill["side"] == "buy" else -1)
            balance -= signed * price
            size = 1
        assert identity not in seen
        seen.add(identity)
        assert signed == Decimal(reported[1]) and abs(signed) == Decimal(
            req["quantity"]
        )
        quantity += signed
        assert quantity * size == [1, 0, 1][index]
        equity = balance if kind == "mt5" else balance + quantity * price
        assert equity == 1000
        if signal + 1 < len(observations):
            assert Decimal(observations[signal + 1][5]) == balance
            assert Decimal(observations[signal + 1][4]) == quantity
        ledger.append(
            dict(
                decision=submission["decision_id"],
                client=client,
                ticket=ticket,
                fill=identity,
                quantity=str(quantity),
                cash=str(balance),
                equity=str(equity),
            )
        )
    return ledger


@pytest.mark.parametrize("kind", ["ibkr", "alpaca"])
def test_rank_round_trip(tmp_path, monkeypatch, kind):
    """两股原单拆为两笔。晚到费用改变可用现金，持仓从真实回报恢复后再卖出。"""
    settings = setup(tmp_path / "workspace", monkeypatch, rank=True)
    with ExitStack() as stack:
        lane = Lane(stack, settings, kind, tmp_path / kind, rank=True)
        lane.venue.stage_entry = True
        for index in range(2):
            if index:
                Deployments(settings).transition(lane.dep, "active", "核对原票后接续")
            lane.start()
            until = time.monotonic() + 35
            while (
                lane.worker.poll() is None
                and len(lane.sent) <= index
                and time.monotonic() < until
            ):
                time.sleep(0.1)
            assert len(lane.sent) == index + 1, (lane.root / "worker.log").read_text()[
                -1800:
            ]
            if not index:
                partial = lane.request("inventory")
                ticket = lane.request("order", client=lane.sent[0][0])
                assert partial["positions"] == {"TEST": "1"}
                assert Decimal(partial["cash"]) == 900
                assert (
                    ticket["state"] == "partially_filled"
                    and Decimal(ticket["filled_quantity"]) == 1
                )
                assert len(lane.venue.executions) == 1
                with lane.server.control.mutex:
                    lane.venue.complete_entry()
                done = lane.request("order", client=lane.sent[0][0])
                assert (
                    done["order_id"] == ticket["order_id"] and done["state"] == "filled"
                )
                assert Decimal(done["filled_quantity"]) == 2
                write_json(
                    tmp_path / "partial.json",
                    dict(partial=partial, ticket=ticket, done=done),
                )
            time.sleep(1.4)
            lane.close()
            assert lane.sent[-1][1:] == (2, "sell" if index else "buy")
            assert len(lane.venue.executions) == 2 * (index + 1) + int(
                kind == "alpaca" and index == 1
            )
            facts = lane.request("inventory")
            assert facts["positions"] == ({} if index else {"TEST": "2"})
            assert Decimal(facts["cash"]) == (999 if index else 800)
            if not index:
                lane.venue.late_fee(kind)
                assert Decimal(lane.request("inventory")["cash"]) == 799
            lane.account.require_known_outcomes()
        assert lane.account.inventory()[0].equity == 999


@pytest.mark.parametrize("interrupted,other", [("mt5", "alpaca"), ("alpaca", "mt5")])
def test_parallel_receipt_loss(tmp_path, monkeypatch, interrupted, other):
    """首单已被接收时切断一户回执。另一户须按基准执行完三笔。"""
    import requests

    settings = setup(tmp_path / "workspace", monkeypatch)
    with ExitStack() as stack:
        bad, good = [
            Lane(stack, settings, k, tmp_path / k) for k in (interrupted, other)
        ]
        send = bad.account.broker.session.request

        def disconnect(method, *args, **kwargs):
            """丢弃真实协议对端成功返回的首单回执。"""
            response = send(method, *args, **kwargs)
            if method == "POST":
                assert response.status_code == 200
                raise requests.Timeout("模拟回执中断")
            return response

        monkeypatch.setattr(bad.account.broker.session, "request", disconnect)
        bad.start()
        good.start()
        state = good.wait(3)
        verify(state, other)
        assert not good.request("status")["halted"]
        assert bad.worker.wait(timeout=35) != 0
        bad.worker = None
        output = (bad.root / "worker.log").read_text()
        reason = "BridgeTransportError" if interrupted == "mt5" else "Timeout"
        assert (
            f"PermissionError: {reason}" in output and "BrokenPipeError" not in output
        ), output[-2000:]
        (order,) = bad.venue.sent or bad.sent
        client = order["comment"] if interrupted == "mt5" else order[0]
        assert len(bad.venue.deals or bad.venue.executions) == 1
        assert bad.account.submission_phase(client) == "unknown"
        assert bad.account.kill_switch.status().state == "halted"
        if interrupted == "mt5":
            assert bad.request("status")["review_error"] == "BridgeTransportError"
        assert good.request("status")["review_error"] is None
        with pytest.raises(PermissionError, match="unknown"):
            bad.account.require_known_outcomes()
        write_json(
            tmp_path / "lost.json",
            dict(client=client, interrupted=interrupted, other=other, completed=state),
        )


def test_shared_stale_quotes(tmp_path, monkeypatch):
    """两端依赖同一失效行情时间。未通过各自的可知时刻检查前均不能下单。"""
    from qrs.deployment.runtime import attached

    rejected = {}
    query = attached.query

    def record(link, row):
        """记录服务端拒绝原因，客户端只收到异常类型。"""
        try:
            return query(link, row)
        except ValueError as error:
            if row["action"] == "quote":
                rejected[link.account.broker.adapter_id] = str(error)
            raise

    monkeypatch.setattr(attached, "query", record)
    settings = setup(tmp_path / "workspace", monkeypatch)
    stale = datetime.now(UTC) - timedelta(hours=1)
    with ExitStack() as stack:
        a, b = [Lane(stack, settings, k, tmp_path / k) for k in ("mt5", "alpaca")]
        tick = a.venue.symbol_info_tick
        rest = b.account.broker.session.request

        def prices(symbol):
            """假终端返回上小时报价。"""
            return dict(tick(symbol), time_msc=int(stale.timestamp() * 1000))

        def response(method, url, **kwargs):
            """保留 REST 原生报文，用相同的过期报价时间。"""
            r = rest(method, url, **kwargs)
            if url.endswith("/quotes/latest"):
                body = r.json()
                body["quote"]["t"] = stale.isoformat()
                r._content = json.dumps(body).encode()
            return r

        monkeypatch.setattr(a.venue, "symbol_info_tick", prices)
        monkeypatch.setattr(b.account.broker.session, "request", response)
        a.start()
        b.start()
        # 两个进程都预期异常退出，先回收两端，避免清理时的断言覆盖首个失败。
        exits = {}
        for lane in (a, b):
            exits[lane.dep] = lane.worker.wait(timeout=35)
            lane.worker = None
        for lane in (a, b):
            output = (lane.root / "worker.log").read_text()
            assert exits[lane.dep] != 0
            assert "latest_quote" in output and "ValueError" in output, output[-1300:]
            assert "ResourceBusy" not in output
            assert not lane.venue.sent and not lane.sent
            # 报价过期只撤销策略权限。账户服务仍响应人工控制，退出时才整户停单。
            assert not lane.request("status")["halted"]
            control = Deployments(settings).control(lane.dep)
            assert control["state"] == "paused" and control["revision"] == 3
            assert not Deployments(settings).permits_submission(
                lane.dep, datetime.now(UTC)
            )
        assert rejected == {"alpaca": "stale_quote", "mt5": "stale_quote"}
    for lane in (a, b):
        assert lane.account.kill_switch.status().state == "halted"
