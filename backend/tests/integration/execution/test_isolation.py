"""按正式配置验证隔离边界、唯一发送权、重建前提与持久事实完整性。"""

import hashlib
import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from qrs.execution import service
from qrs.execution.account import Account, Denied
from qrs.execution.binding import sender
from qrs.execution.facts import Adoption
from qrs.execution.journal import PAGE, Journal, as_bytes, cursor_path
from qrs.execution.query import Reader, read
from qrs.execution.release import Deployment, resolve
from qrs.io import read_json, sha256_file

from .test_account import Wire, ask, opened, permit, scope, snapshot


@pytest.fixture
def target(tmp_path):
    """只准备最小工作区标记，确保解析过程本身没有写入。"""
    (tmp_path / "qrs-workspace.json").write_text('{"schema_version":"1.0"}')
    plan = Deployment(
        name="test",
        # 主机排他锁跨工作区生效。独立作业各用独立模拟账户，重连仍用同一身份。
        scope=scope(account=secrets.token_hex(10)),
        parameters={},
        simulation=dict(cash=10000, fee=".01"),
    )
    r = resolve(plan, tmp_path, None)
    assert not (tmp_path / "storage").exists()
    assert r.evidence()["notifications"] == "disabled"
    return plan, r


@pytest.mark.parametrize(
    "item",
    [
        "ledger",
        "ledger_cursor",
        "lock",
        "registration",
        "quota",
        "venue",
        "venue_cursor",
        "runtime",
        "storage",
        "notifications",
    ],
)
def test_check_isolation_before_first_write(item, target, tmp_path, monkeypatch):
    """将一个解析结果指向隔离区外的独立空目录，核验拒绝发生在任何落盘之前。"""
    plan, r = target
    outside = tmp_path.parent / (tmp_path.name + "-empty")
    outside.mkdir()
    if item in {"runtime", "storage"}:
        monkeypatch.setenv(f"QRS_{item.upper()}_ROOT", str(outside))
    else:
        path = (
            tmp_path / "configs/notifications"
            if item == "notifications"
            else Path(r.evidence()[item])
        )
        path.parent.mkdir(exist_ok=True, parents=True)
        path.symlink_to(outside)
    before = set(tmp_path.rglob("*"))
    with pytest.raises(ValueError, match="未隔离"):
        resolve(plan, tmp_path, None)
    assert before == set(tmp_path.rglob("*")) and not list(outside.iterdir())


@pytest.mark.parametrize(
    ("broker", "distribution", "extra"),
    [
        ("paper_sim", "vnpy", "vnpy"),
        ("alpaca", "vnpy-portfoliostrategy", "vnpy"),
        ("ibkr", "vnpy", "ibkr"),
        ("ibkr", "vnpy-portfoliostrategy", "ibkr"),
        ("ibkr", "ibapi", "ibkr"),
        ("ibkr", "vnpy-ib", "ibkr"),
    ],
)
def test_release_dependency_guidance(monkeypatch, broker, distribution, extra):
    """分别指出实际缺少的包和所选券商需要的完整扩展。"""
    from importlib import metadata

    from qrs.execution.release import environment
    from qrs.optional_dependencies import MissingOptionalDependency

    def installed(name):
        """只替换本测试的依赖清单，不触发交易模块导入。"""
        if name == distribution:
            raise metadata.PackageNotFoundError(name)
        return "test"

    monkeypatch.setattr(metadata, "version", installed)
    with pytest.raises(MissingOptionalDependency) as caught:
        environment(broker)
    assert caught.value.module == distribution.replace("-", "_")
    assert caught.value.extra == extra and f"qrs-sven[{extra}]" in str(caught.value)
    if distribution == "ibapi":
        assert "官方 IBKR" in str(caught.value) and "单独安装" in str(caught.value)


def test_independent_account_pauses(target, tmp_path):
    """同一工作区两户同时写控制修订，各自只读回放，不共用发送权和停单原因。"""
    first, _ = target
    second = first.model_copy(
        update={"name": "another", "scope": scope(account=secrets.token_hex(10))}
    )
    ready = Barrier(2, timeout=15)

    def pause(plan):
        """两个真实登记和日志同时打开，只有第二户收到整户停单。"""
        r = resolve(plan, tmp_path, None)
        wire = Wire()
        wire.identity = ("paper_sim", "paper", plan.scope.account)
        with (
            sender(r, action="claim", previous=None, paper=True) as bind,
            closing(Journal(r.ledger, create=True)) as journal,
            closing(Journal(r.venue, create=True)),
        ):
            account = Account(journal, wire.clock, wire)
            account.prepare(plan.scope, plan.name)
            account.claim(snapshot(account=plan.scope.account))
            permit(account, mode="ACTIVE", paused=False)
            bind()
            ready.wait()
            account.control(
                reason=plan.name,
                operator="test",
                expected=account.epoch,
                paused=True,
                mode="HALTED" if plan is second else None,
            )
            assert not wire.sent
        return read(r.ledger)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(pause, (first, second))
    for fact, plan, mode in ((a, first, "ACTIVE"), (b, second, "HALTED")):
        assert fact["paused"] and fact["mode"] == mode
        assert fact["reason"] == plan.name and fact["written"] == 0
        assert fact["account"] == plan.scope.account[:6]


def test_sender_and_lost_storage(target):
    """只读副本不能替代原账户库，原库不存在也不能自动重开模拟券商。"""
    _, r = target

    def start(action, previous=None):
        """每次使用相同主机登记。"""
        return sender(r, action=action, previous=previous, paper=True)

    venue = r.venue
    with start("claim") as bind:
        r.ledger.touch()
        cursor_path(r.ledger).touch()
        venue.touch()
        cursor_path(venue).touch()
        bind()
        original = read_json(r.owner)
        with pytest.raises(OSError):
            with start("resume"):
                pytest.fail("已取得第二份发送权")
    with start("resume"):
        assert read_json(r.owner) == original
    other = r.account.with_name("other")
    other.mkdir()
    (other / r.ledger.name).write_bytes(r.ledger.read_bytes())
    # 同一发送者指向另一份账本时，即使路径存在也不能接管。
    with (
        pytest.raises(Denied, match="账本"),
        sender(replace(r, account=other), action="resume", previous=None, paper=True),
    ):
        pytest.fail("错误账本获得发送权")
    r.ledger.unlink()
    venue.unlink()
    cursor_path(r.ledger).unlink()
    cursor_path(venue).unlink()
    digest = sha256_file(r.owner)
    for action, proof in (("claim", digest), ("restore", digest), ("claim", None)):
        with pytest.raises(Denied):
            with start(action, proof):
                pytest.fail("丢失券商库后自动重设基线")
    assert not r.ledger.exists() and read_json(r.owner) == original


@pytest.mark.parametrize("offset", [0, PAGE])
def test_tampered_journal(tmp_path, offset):
    """头部缺失及中间原件改写都要暴露。"""
    path = tmp_path / "facts.journal"
    a = opened(path)
    a.store.close()
    before = read(path)
    assert before["sequence"] >= 2 and before["matched"]
    with path.open("r+b") as stream:
        stream.seek(offset)
        stream.write(bytes(32))
    with pytest.raises(ValueError, match="日志断裂"):
        read(path)


@pytest.fixture
def overnight(tmp_path):
    """首日接管底仓并保存已核实的原合约与策略检查点。"""
    s = scope(broker="ibkr", session="regular", base_symbols=["XYZ"])
    plan = Deployment(
        name="overnight",
        scope=s,
        gateway=dict(
            port=4003, client_id=9, lines=2, contracts={"XYZ": 410, "ABC": 411}
        ),
        parameters={},
    )
    manifest = as_bytes(dict(plan=plan))
    digest = hashlib.sha256(manifest).hexdigest()
    folder = tmp_path / "releases" / digest
    folder.mkdir(parents=True)
    (folder / "release.json").write_bytes(manifest)
    r = SimpleNamespace(
        root=tmp_path, ledger=tmp_path / "facts.journal", quota=tmp_path / "quota"
    )
    wire = Wire()
    wire.identity = ("ibkr", "paper", s.account)
    with closing(Journal(r.ledger, create=True)) as store:
        a = Account(store, wire.clock, wire)
        a.prepare(s, digest)
        lot = Adoption(owner=s.strategy, role="base", symbol="XYZ", quantity=3)
        a.claim(snapshot(positions={"XYZ": 3}), (lot,))
        a.checkpoint(owner=s.strategy, cursor=0, state={"rule": {"losses": 2}})
        a.commit()
    return r, plan, folder


@pytest.mark.parametrize("change", ["dropped", "role", "contract", "untrusted", "pool"])
def test_restart_upgrade_keeps_existing_custody(overnight, change, monkeypatch):
    """先断开再换版和原地换版都须保留原仓。拒绝发生在联系外部网关之前。"""
    r, prior, folder = overnight
    candidate = prior.model_dump(mode="json")
    scope_data = candidate["scope"]
    contracts = candidate["gateway"]["contracts"]
    if change == "dropped":
        contracts.pop("XYZ")
        scope_data.update(symbols=["ABC"], base_symbols=[])
    elif change == "role":
        scope_data.update(base_symbols=[])
    elif change == "contract":
        contracts["XYZ"] += 10
    elif change == "untrusted":
        with closing(Journal(r.ledger)) as store:
            a = Account(store, Wire().clock, None)
            a.mismatch("cash", {})
            a.commit()
    else:
        contracts.pop("ABC")
        contracts["NEW"] = 482
        scope_data.update(symbols=["XYZ", "NEW"])
    new = Deployment.model_validate(candidate)
    calls = []

    def transport(plan, resources):
        """只标记通过初审，永不发起实际连接。"""
        calls.append(plan)
        raise OSError("probe")

    monkeypatch.setattr(service, "external_broker", transport)
    before = read(r.ledger)
    app = service.Service(folder.with_name("a" * 64), new, r)
    with closing(app):
        with pytest.raises(OSError if change == "pool" else Denied):
            app.start("upgrade", lambda: pytest.fail("unexpected bind"), "operator")
    assert calls == ([new] if change == "pool" else [])
    assert read(r.ledger) == before
    wire = Wire()
    wire.identity = ("ibkr", "paper", prior.scope.account)
    with closing(service.Service(folder, prior, r)) as active:
        active.a = Account(Journal(r.ledger), wire.clock, wire)
        active.a.connected = True
        args = (active.a.epoch, new, "a" * 64)
        if change == "pool":
            active._allow_change(*args)
        else:
            with pytest.raises(Denied):
                active._allow_change(*args)


@pytest.mark.parametrize("mode", ["same", "next", "market", "lost", "contract"])
def test_offline_validation_uses_existing_decision(
    overnight, mode, monkeypatch, capsys
):
    """正式检查入口应交给规则与实际启动相同的检查点，单独行情预检隔离账户。"""
    r, plan, folder = overnight
    before = read(r.ledger)
    if mode != "same":
        candidate = plan.model_dump(mode="json")
        candidate["name"] = "next"
        if mode == "market":
            candidate["gateway"]["market_only"] = True
        if mode == "contract":
            candidate["gateway"]["contracts"]["XYZ"] += 10
        plan = Deployment.model_validate(candidate)
        folder = folder.with_name("b" * 64)
    if mode == "lost":
        r.ledger = r.ledger.with_name("empty.journal")
    r.evidence = lambda: {}
    sent = []

    def probe(path, job, *, state):
        """捕获账户实际发给子进程的载荷，禁止启动进程和网关。"""
        assert path == folder and job == "strategy"
        sent.append(state)
        return SimpleNamespace(pid=3), None

    loaded = dict(pid=3, release=folder.name, rule="rule", clock=None, coverage=None)
    monkeypatch.setattr(
        service, "__file__", str(folder / "platform/qrs/execution/service.py")
    )
    monkeypatch.setattr(service, "resolve", lambda *_: r)
    monkeypatch.setattr(service, "verify", lambda *_: (plan, {"resources": {}}))
    monkeypatch.setattr(service, "run_child", probe)
    monkeypatch.setattr(service, "receive", lambda _: loaded)
    monkeypatch.setattr(service, "close_child", lambda *_: None)
    args = folder, folder.name, None, plan.scope.account, "validate", None, "probe"
    if mode == "contract":
        with pytest.raises(Denied):
            service.run(*args)
        assert not sent
        return
    service.run(*args)
    assert sent == [None if mode in {"market", "lost"} else {"rule": {"losses": 2}}]
    result = json.loads(capsys.readouterr().out)
    assert result["market"]["conflicts"] == [] and not r.quota.exists()
    if mode in {"same", "next"}:
        assert result["basis"]["sequence"] == before["sequence"]
        assert result["basis"]["release"] == before["release"]
        assert result["basis"]["source"] == "ledger"
        assert read(r.ledger) == before
    else:
        assert result["basis"]["source"] == "configuration"
        assert r.ledger.exists() == (mode == "market")


@pytest.mark.parametrize("defect", ["account", "state", "feedback"])
def test_validation_preserves_original_account_and_unread_receipts(overnight, defect):
    """预检拒绝跨账户和原仓无状态的错配。不得提前消费后来送达的拒绝回报。"""
    r, plan, _ = overnight
    wire = Wire()
    wire.identity = ("ibkr", "paper", plan.scope.account)
    if defect == "account":
        candidate = plan.model_dump(mode="json")
        candidate["scope"]["account"] = secrets.token_hex(10)
        plan = Deployment.model_validate(candidate)
        with pytest.raises(Denied, match="账本身份"):
            service._validation_state(plan, r)
        return
    with closing(Journal(r.ledger)) as store:
        a = Account(store, wire.clock, wire)
        if defect == "state":
            a.checkpoint(owner=a.scope.strategy, cursor=0, state={})
        else:
            assert ask(a, symbol="ABC", flush=False)
        a.commit()
    assert not wire.sent
    if defect == "state":
        with pytest.raises(ValueError, match="原仓缺少"):
            service._validation_state(plan, r)
        return
    before = read(r.ledger)
    state, basis = service._validation_state(plan, r)
    assert state == {"rule": {"losses": 2}}
    assert basis["consumed"] == 0 and basis["total"] == 1
    assert read(r.ledger) == before


@pytest.fixture
def migration(tmp_path, monkeypatch, request):
    """账户与撮合库固定在隔离存储，原工作区外另有一条默认入口链接。"""
    old, new = tmp_path / "workspace", tmp_path / "workspaces/local"
    old.mkdir()
    new.parent.mkdir()
    new.symlink_to(old, target_is_directory=True)
    (old / "qrs-workspace.json").write_text('{"schema_version":"1.0"}')
    monkeypatch.setenv("QRS_WORKSPACE", str(old))
    plan = Deployment(
        name="move",
        scope=scope(account=secrets.token_hex(10), base_symbols=["XYZ"]),
        parameters={},
        simulation=dict(cash=10000, fee=".01"),
    )
    r = resolve(plan, tmp_path, None)
    published = plan.model_dump(mode="json")
    if variant := getattr(request, "param", None):
        # 历史发布缺少底仓买入窗口。合法摘要与实际权限对应关系分别验证。
        assert published["scope"].pop("base_buy") is None
        if variant == "changed":
            published["scope"]["max_age"] -= 1
            assert Deployment.model_validate(published).scope != plan.scope
        elif variant == "unknown":
            published["scope"]["unknown"] = True
    manifest = as_bytes(dict(plan=published, resources=r.evidence()))
    digest = hashlib.sha256(manifest).hexdigest()
    folder = r.root / "releases" / digest
    folder.mkdir(parents=True)
    (folder / "release.json").write_bytes(manifest)
    wire = Wire()
    wire.identity = ("paper_sim", "paper", plan.scope.account)
    with (
        sender(r, action="claim", previous=None, paper=True) as bind,
        closing(Journal(r.ledger, create=True)) as db,
        closing(Journal(r.venue, create=True)) as venue,
    ):
        a = Account(db, wire.clock, wire)
        a.prepare(plan.scope, digest)
        lot = Adoption(owner=plan.scope.strategy, role="base", symbol="XYZ", quantity=3)
        a.claim(snapshot(account=plan.scope.account, positions={"XYZ": 3}), (lot,))
        a.checkpoint(owner=plan.scope.strategy, cursor=0, state={"rule": {"losses": 2}})
        a.commit()
        venue.commit([("opening", {"XYZ": 3})], wire.now)
        bind()

    def resources():
        """每次使用当前实际工作区重新解析。"""
        return resolve(plan, tmp_path, None)

    def move():
        """只解除指向原目录的那一条链接。"""
        assert new.is_symlink() and new.resolve() == old
        new.unlink()
        old.rename(new)
        monkeypatch.setenv("QRS_WORKSPACE", str(new))

    return SimpleNamespace(
        variant=variant,
        old=old,
        new=new,
        move=move,
        resources=resources,
        r=r,
        folder=folder,
        digest=digest,
        wire=wire,
    )


@pytest.mark.parametrize("migration", ["previous", "changed", "unknown"], indirect=True)
def test_read_prior_scope(migration):
    """原发布的缺省权限按合同解释。权限变更及未知字段仍拒绝投影。"""
    r = migration.r
    with closing(Reader(r.settings, r.ledger)) as viewer:
        if migration.variant == "previous":
            a = viewer.refresh()
            assert a.scope.base_buy is None and a.net() == {"XYZ": 3}
            assert viewer.refresh() is a
        else:
            with pytest.raises(ValueError):
                viewer.refresh()


@pytest.mark.parametrize("public_scope", ["published", "workspace"])
def test_local_execution_directory(migration, monkeypatch, public_scope):
    """核对本机账户只读、权限边界和多次刷新。已知账户缺失不能变成空目录。"""
    from fastapi.testclient import TestClient

    from qrs.api.app import create_app

    r = migration.r
    r.settings.ensure_directories()
    monkeypatch.setenv("QRS_PUBLIC_SCOPE", public_scope)
    url = "/api/execution"
    public = {"x-quant-reader": "public"}
    owner = sha256_file(r.owner)
    folder = r.ledger.parent
    away = folder.parents[2] / "unavailable"
    with TestClient(create_app(r.settings)) as client:
        assert client.get(url, headers=public).status_code == 403
        assert client.post(url).status_code == 405
        with closing(Journal(r.ledger)) as db:
            account = Account(db, migration.wire.clock, migration.wire)
            first = client.get(url)
            assert first.status_code == 200
            assert "no-store" in first.headers["cache-control"]
            assert first.json()["unavailable"] == 0
            (row,) = first.json()["accounts"]
            assert row["release"] == migration.digest
            assert account.scope.account not in first.text
            assert row["sequence"] == db.sequence
            assert row["mode"] == "HALTED" and row["paused"]
            (holding,) = row["holdings"]
            assert (holding["symbol"], holding["quantity"]) == ("XYZ", 3)
            account.control(
                reason="private-reason",
                operator="private-operator",
                expected=account.epoch,
                all_stopped=True,
            )
            updated = client.get(url)
            assert "private-" not in updated.text
            state = updated.json()
            assert state["accounts"][0]["sequence"] == row["sequence"] + 1
            assert state["accounts"][0]["all_stopped"]
        assert client.get(url, headers=public).status_code == 403
        folder.rename(away)
        for _ in range(2):
            assert client.get(url).json() == {"accounts": [], "unavailable": 1}
        away.rename(folder)
        assert client.get(url).json() == state
        # 水位损坏也要丢弃成功缓存，拒绝把未读到的记录解释为持仓已清。
        cursor = cursor_path(r.ledger)
        previous = cursor.read_bytes()
        cursor.write_bytes(b"?")
        assert client.get(url).json() == {"accounts": [], "unavailable": 1}
        cursor.write_bytes(previous)
        assert client.get(url).json() == state
    assert sha256_file(r.owner) == owner and not migration.wire.sent


def test_query_worker_exit(migration):
    """只读子进程消失时本次查询报错，下次从原账重建，不能漏报曾见过的账户。"""
    from concurrent.futures.process import BrokenProcessPool

    from qrs.api.queries.execution import ExecutionQuery

    r = migration.r
    files = [r.owner, r.ledger, cursor_path(r.ledger)]
    before = [sha256_file(f) for f in files]
    folder = r.ledger.parent
    away = folder.parents[2] / "unavailable"
    with closing(ExecutionQuery()) as query:
        assert query.worker is None
        view = query.directory(r.settings)
        assert not view.unavailable and len(view.accounts) == 1
        worker = query.worker
        assert worker.submit(os.getpid).result(timeout=10) != os.getpid()
        with pytest.raises(BrokenProcessPool):
            worker.submit(os._exit, 7).result(timeout=10)
        with pytest.raises(BrokenProcessPool):
            query.directory(r.settings)
        assert query.worker is None
        folder.rename(away)
        assert query.directory(r.settings).unavailable == 1
        away.rename(folder)
        assert query.directory(r.settings) == view
    assert [sha256_file(f) for f in files] == before and not migration.wire.sent


@pytest.mark.parametrize("migration", [None, "previous"], indirect=True)
def test_history_follows_ledger_without_sender_registration(migration, tmp_path):
    """工作区改名后，查账不需要发送权，旧发布也不能在新路径直接交易。"""
    from typer.testing import CliRunner

    from qrs.execution.cli import _chosen, app

    m = migration
    before = read(m.r.ledger)
    m.move()
    r = m.resources()
    r.owner.unlink()
    with closing(Reader(r.settings, r.ledger)) as viewer:
        assert viewer.refresh().strategy_state("alpha") == {"rule": {"losses": 2}}
        assert viewer.refresh().net() == {"XYZ": 3}
    result = CliRunner().invoke(
        app,
        ["status", str(m.folder), m.digest, "--sandbox", str(tmp_path), "--offline"],
        catch_exceptions=False,
    )
    assert json.loads(result.stdout) == json.loads(as_bytes(before))
    with pytest.raises(ValueError, match="实际路径"):
        _chosen(m.folder, m.digest, tmp_path, None, account_only=True)
    with pytest.raises(Denied), sender(r, action="resume", previous=None, paper=True):
        pytest.fail("无账户登记时获得发送权")
    assert not r.owner.exists() and not m.wire.sent


def test_restart_depends_on_original_ledger_not_host(migration):
    """旧登记保留原件。换环境仍用同一账本、同一停单和同一消费位置。"""
    m = migration
    r = m.r
    before = read(r.ledger)
    assert "host" not in read_json(r.owner)["execution"]
    old = dict(
        execution=dict(host="other", workspace="/old", account=[str(r.ledger), 9, 17]),
        relocation={"previous": "archived"},
    )
    r.owner.write_bytes(as_bytes(old))
    m.move()
    with sender(m.resources(), action="upgrade", previous=None, paper=True):
        assert read(r.ledger) == before
    assert read_json(r.owner) == old and not m.wire.sent
