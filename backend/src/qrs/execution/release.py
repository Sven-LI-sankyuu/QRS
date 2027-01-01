"""从正式工作区登记冻结独立发布。写入任何目标前，统一解析资源范围和外部账户身份。"""

import hashlib
import json
import os
import platform
import pwd
import shutil
import sys
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from importlib import metadata
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from qrs.config import Settings, get_settings
from qrs.io import read_json, sha256_file
from qrs.optional_dependencies import MissingOptionalDependency
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import require_isolation
from qrs.storage.plugin_snapshots import verify_plugin_snapshot
from qrs.storage.workspace_sources import DOMAINS, combine, records, snapshot_root

from .contracts import Contract, Key, Money, Scope, Shares, Symbol
from .facts import Adoption
from .journal import as_bytes, cursor_path


class MarketSource(Contract):
    """另一条已登记的本机模拟行情连接。只接收合约与行情，交易身份仍由账户决定。"""

    account: str = Field(pattern=r"^[a-f0-9]{20}$")
    port: int = Field(gt=0, le=65535)
    client_id: Shares


class Gateway(Contract):
    """本地独立盈透模拟网关，限定实际合约和行情预算。"""

    port: int = Field(gt=0, le=65535)
    client_id: Shares
    contracts: dict[Symbol, Shares]
    lines: Shares
    quotes: Literal["ibkr", "alpaca_iex"] = "ibkr"
    iex_key_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{20}$")
    source: MarketSource | None = None
    market_only: bool = False
    recover_minutes: bool = False
    record_only: tuple[Symbol, ...] = ()
    bars: tuple[Symbol, ...] = ()
    priority: tuple[Symbol, ...] = ()
    rotation_seconds: float = Field(default=5, gt=0, le=10)
    bar_limit: Shares = 60

    @model_validator(mode="after")
    def allocation(self):
        """连续五秒线和报价各占一路。给保护报价留出抢占位置。"""
        if self.recover_minutes and (self.market_only or not self.strategy_bars):
            raise ValueError("分钟回补须绑定交易策略已分配的实时连续线")
        if self.source and (self.quotes != "ibkr" or self.source.port == self.port):
            raise ValueError("独立行情须绑定不同端口的盈透模拟连接")
        if self.iex_key_digest and self.quotes != "alpaca_iex":
            raise ValueError("只有单场所工程行情可以指定 Alpaca 来源")
        for items in (self.bars, self.priority, self.record_only):
            if len(set(items)) != len(items) or not set(items) <= self.contracts.keys():
                raise ValueError("行情订阅重复或缺少合约")
        if self.quotes == "alpaca_iex" and (
            self.bars or self.priority or self.record_only or len(self.contracts) > 2
        ):
            raise ValueError("独立模拟的单场所报价只验证两只常驻证券，不参与盈透轮换")
        if len(self.bars) > self.bar_limit:
            raise ValueError(
                f"新增连续线超过十分钟配额 {self.bar_limit}，涉及 {self.bars}"
            )
        rotate = bool(self.record_only and self.contracts.keys() - set(self.priority))
        if len(self.bars) + max(1, len(self.priority) + rotate) > self.lines:
            raise ValueError(
                f"配额 {self.lines} 不足，连续线 {self.bars}，报价 {self.priority}"
            )
        return self

    @property
    def strategy_bars(self):
        """额外观察共用配额，交易时钟仅分发策略声明的连续线。"""
        return tuple(k for k in self.bars if k not in self.record_only)

    def coverage(self, *, bars, fixed, rotation, quote_slots):
        """冻结的连续线和常驻报价必须可分配，轮换池还须有独立的可用席位。"""
        for group in (bars, fixed, rotation):
            if not isinstance(group, (list, tuple)) or len(set(group)) != len(group):
                raise ValueError("行情需求必须是无重复的证券序列")
        standby = set(fixed)
        pool = set(rotation)
        if extra := (set(bars) | standby | pool).intersection(self.record_only):
            raise ValueError(f"策略不能使用仅记录的行情 {sorted(extra)}")
        if missing := (set(bars) | standby | pool) - self.contracts.keys():
            raise ValueError(f"行情需求缺少合约 {sorted(missing)}")
        if missing := set(bars) - set(self.bars):
            raise ValueError(f"缺少连续线 {sorted(missing)}")
        if pool & standby:
            raise ValueError("常驻和轮换报价不能重复计数")
        if type(quote_slots) is not int or not (
            len(standby) + bool(pool) <= quote_slots <= len(standby) + len(pool)
        ):
            raise ValueError("所需同时报价路数与常驻及轮换池不一致")
        locked = standby.union(self.priority)
        needed = len(locked) + min(len(pool - locked), quote_slots - len(standby))
        available = self.lines - len(self.bars)
        if needed > available:
            raise ValueError(
                f"双边报价需 {needed} 路，可用 {available} 路，常驻 {sorted(locked)}，"
                f"轮换 {sorted(pool - locked)}"
            )
        return dict(
            bars=bars,
            fixed=fixed,
            rotation=rotation,
            quote_slots=quote_slots,
            priority=self.priority,
            lines=self.lines,
            bar_limit=self.bar_limit,
        )


class Simulation(Contract):
    """两端独立撮合使用相同的开户资金、逐股费用及整户快照与逐笔的到达顺序。"""

    cash: Money
    fee: Decimal = Field(ge=0)
    snapshot_first: bool = False
    inventory: dict[Symbol, tuple[Shares, Money]] = Field(default_factory=dict)


class Deployment(Contract):
    """一次冻结只选择一份规则、一个输入入口和一个券商。"""

    name: Key
    scope: Scope
    hook: Key | None = None
    parameters: dict
    simulation: Simulation | None = None
    gateway: Gateway | None = None
    adopted: tuple[Adoption, ...] = ()
    opening_rule: dict | None = None

    @model_validator(mode="after")
    def resources(self):
        """策略和连接的具体声明须匹配。"""
        s = self.scope
        if (
            self.gateway
            and self.gateway.source
            and self.gateway.source.account == s.account
        ):
            raise ValueError("独立行情不能与交易账户重合")
        if (s.broker == "paper_sim") != bool(self.simulation) or (
            s.broker == "ibkr"
        ) != bool(self.gateway):
            raise ValueError("撮合来源声明冲突")
        if (g := self.gateway) and (
            set(g.record_only).intersection(s.symbols)
            or set(g.contracts) != set(s.symbols).union(g.record_only)
            or len(set(g.contracts.values())) != len(g.contracts)
            or any(p.symbol not in s.symbols for p in self.adopted)
        ):
            raise ValueError("合约或已登记配额不完整")
        if s.broker == "alpaca" and not self.hook:
            raise ValueError("延长时段采样须冻结工作区时钟")
        if s.broker == "alpaca" and (self.adopted or self.opening_rule is not None):
            raise ValueError("延长时段模拟须从空仓空单建账")
        if self.opening_rule is not None and not self.opening_rule:
            raise ValueError("接管时的策略检查点不能为空")
        if any(p.owner == s.strategy for p in self.adopted) and not self.opening_rule:
            raise ValueError("托管给本策略的原仓必须提供核实后的规则检查点")
        if self.simulation:
            from collections import Counter

            assigned = Counter()
            for p in self.adopted:
                if p.stop or p.protect_at or p.role == "strategy":
                    raise ValueError("本地模拟只支持从明确的底仓或人工仓开账")
                assigned[p.symbol] += p.quantity
            actual = {k: n for k, (n, _) in self.simulation.inventory.items()}
            if assigned != actual or not set(assigned) <= set(s.symbols):
                raise ValueError("模拟开户的数量、证券与逐仓归属不符")
        return self

    def initial_state(self):
        """首次接管时原生持仓来自已确认的逐仓归属。策略决策只来自显式检查点。"""
        if self.opening_rule is None:
            return None
        return dict(
            rule=self.opening_rule,
            positions={
                p.symbol + ".SMART": p.quantity
                for p in self.adopted
                if p.owner == self.scope.strategy
            },
            orders=[],
        )


@dataclass(frozen=True)
class Resources:
    """登记、账户及券商独立账本和唯一发送锁的实际路径。"""

    settings: Settings
    root: Path
    account: Path
    owner: Path
    quota: Path
    key: str
    market_quota: Path | None = None

    @property
    def ledger(self):
        """账户日志与模拟券商账本分离。"""
        return self.account / "account.journal"

    @property
    def venue(self):
        """只有本地撮合进程可修改此处的券商原件。"""
        return self.account / "venue.journal"

    @property
    def socket(self):
        """使用本机抽象地址，避免工作区路径长度限制及遗留文件。"""
        return "\0qrs-execution-" + self.key

    def evidence(self):
        """在实际入口给出可复核的资源定位。"""
        return dict(
            workspace=str(self.settings.workspace_root),
            storage=str(self.settings.storage_root),
            runtime=str(self.settings.runtime_root),
            account=str(self.account),
            registration=str(self.owner),
            lock=str(self.owner.with_suffix(".lock")),
            ledger=str(self.ledger),
            ledger_cursor=str(cursor_path(self.ledger)),
            venue=str(self.venue),
            venue_cursor=str(cursor_path(self.venue)),
            quota=str(self.quota),
            **(dict(market_quota=str(self.market_quota)) if self.market_quota else {}),
            notifications="disabled",
        )


def stock_quota(settings, key):
    """同一数据密钥在本机只占一条股票流。登记仅保留公开身份摘要。"""
    if not key or not key.strip():
        raise ValueError("缺少股票流身份")
    digest = hashlib.sha256(key.encode()).hexdigest()[:20]
    return settings.storage_root / "trading_gateways" / f"alpaca-{digest}"


def account_resources(settings, plan):
    """由本机配置和账户身份推导资源，观察端也不信任清单内指定的任意路径。"""
    s = plan.scope
    paper = s.broker == "paper_sim"
    storage = settings.storage_root
    root = storage / "execution"
    directory = root / "accounts" / s.broker / s.account
    host = (
        storage / "host"
        if paper
        else Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state"
    )
    key = hashlib.sha256(
        json.dumps([s.broker, s.environment, s.account]).encode()
    ).hexdigest()
    owner = host / "qrs/account-owners" / (key + ".json")

    def gateway_dir(port):
        """同一回环网关的所有订阅者按实际来源共用配额。"""
        digest = hashlib.sha256(
            f"{s.environment}:loopback:{port}".encode()
        ).hexdigest()[:20]
        return storage / "trading_gateways" / digest

    g = plan.gateway
    quota = gateway_dir(g.port) if g else directory / "quota"
    market_quota = gateway_dir(g.source.port) if g and g.source else None
    if g and g.iex_key_digest:
        market_quota = storage / "trading_gateways" / f"alpaca-{g.iex_key_digest}"
    return Resources(settings, root, directory, owner, quota, key, market_quota)


def resolve(
    plan: Deployment, sandbox: Path | None, external: str | None, *, account_only=False
):
    """严格区分本机演练与单独批准的外部目标。解析过程不得写入或连接。"""
    settings = get_settings(read_only=True)
    work = settings.workspace_root
    if not work:
        raise ValueError("必须明确绑定工作区")
    s, g = plan.scope, plan.gateway
    paper = s.broker == "paper_sim"
    if paper != (sandbox is not None) or (
        external is not None if paper else external != s.account
    ):
        raise PermissionError("请明确指定隔离根或获准的外部模拟账户摘要")
    r = account_resources(settings, plan)
    storage = settings.storage_root
    # 只查询已提交事实或约束在场账户时没有新的网关连接。改坏的配置不能阻断停单。
    if g and not account_only:
        profiles = [
            read_json(p) for p in (storage / "trading_connections").glob("*.json")
        ]

        def registered(account, address):
            """各自验证握手身份。交易连接的行情权限不能代替行情来源的配额。"""
            matches = [
                p
                for p in profiles
                if p["environment"] == s.environment and p["account_digest"] == account
            ]
            if len(matches) != 1 or any(
                matches[0][k] != v
                for k, v in dict(
                    host="127.0.0.1",
                    port=address.port,
                    client_id=address.client_id,
                    login_mode="independent",
                ).items()
            ):
                raise PermissionError("盈透连接或身份与登记不符")
            return matches[0]

        profile = registered(s.account, g)
        if g.source:
            profile = registered(g.source.account, g.source)
        if g.quotes == "alpaca_iex":
            from qrs.data.sources.us.alpaca.stream import alpaca_credentials

            if stock_quota(settings, alpaca_credentials()[0]) != r.market_quota:
                raise PermissionError("单场所数据流与冻结的来源身份不符")
        if (
            profile["market_subscription_limit"],
            profile["market_data_line_limit"],
        ) != (g.bar_limit, g.lines):
            raise PermissionError("盈透行情来源的配额与登记不符")
    if sandbox:
        root, owner, directory, quota = r.root, r.owner, r.account, r.quota
        paths = [
            work,
            work / "qrs-workspace.json",
            settings.config_root,
            settings.storage_root,
            settings.runtime_root,
            snapshot_root(settings),
            snapshot_root(settings) / ".publish.lock",
            root,
            root / "releases",
            owner,
            owner.with_suffix(".lock"),
            directory,
            directory / "sender.lock",
            r.ledger,
            cursor_path(r.ledger),
            r.venue,
            cursor_path(r.venue),
            quota,
            quota / "client.lock",
            quota / "market-subscription-quota.json",
            settings.config_root / "notifications",
            settings.config_root / "notifications/settings.yaml",
            storage / "notifications.db",
            storage / "notifications.db-wal",
            storage / "notifications.db-shm",
            storage / "notifications.db-journal",
        ]
        trees = []
        for domain, name in (("strategies", s.strategy), ("deployments", plan.hook)):
            if name:
                tree = storage / domain / "registrations" / name
                paths.append(tree)
                trees.append(tree)
        require_isolation(sandbox, paths)
        for tree in trees:
            require_isolation(sandbox, tree.rglob("*"))
        from qrs.notifications.settings import load_settings

        cfg = settings.config_root / "notifications"
        if not account_only and cfg.exists() and load_settings(cfg).enabled:
            raise PermissionError("本机隔离禁止通知投递")
    return r


def register(plan, r):
    """使用正式登记合同和不可变插件快照。"""
    from qrs.workspace import register as register_entry

    return [
        register_entry(r.settings, kind, name)
        for kind, name in (("strategy", plan.scope.strategy), ("hook", plan.hook))
        if name
    ]


# 发布仅携带交易链实际依赖。策略进程通过同一包及插件快照启动。
SHARED = (
    "__init__.py",
    "contracts.py",
    "config.py",
    "io.py",
    "optional_dependencies.py",
    "plugins.py",
    "strategy/__init__.py",
    "strategy/definition/contracts.py",
    "storage/atomic.py",
    "storage/locking.py",
    "storage/plugin_snapshots.py",
    "storage/workspace_sources.py",
    "data/__init__.py",
    "data/transport/transport_policy.py",
    "data/transport/provider_transport.py",
    "data/assets/access.py",
    "data/pipelines/timing.py",
    "notifications/settings.py",
)

STREAM = (
    "data/sources/__init__.py",
    "data/sources/us/alpaca/stream.py",
    "data/instruments/__init__.py",
    "data/instruments/bars.py",
    "data/instruments/instruments.py",
    "data/instruments/market_data_contracts.py",
    "data/instruments/quote_schedule.py",
    "data/instruments/subscription.py",
)


def environment(broker):
    """复核实际安装的运行时和交易协议依赖。"""
    names = [
        "pydantic",
        "pydantic-core",
        "vnpy",
        "vnpy-portfoliostrategy",
        "vnpy-sqlite",
        "requests",
        "urllib3",
        "packaging",
        "PyYAML",
        "python-dotenv",
        "exchange-calendars",
    ]
    if broker == "ibkr":
        names.extend(["vnpy-ib", "ibapi"])
    if broker in {"alpaca", "ibkr"}:
        names.append("websockets")
    versions = {"python": platform.python_version()}
    for name in names:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError as exc:
            if name in {
                "ibapi",
                "vnpy-ib",
                "vnpy",
                "vnpy-portfoliostrategy",
                "vnpy-sqlite",
            }:
                extra = "ibkr" if broker == "ibkr" else "vnpy"
                raise MissingOptionalDependency(name.replace("-", "_"), extra) from exc
            raise
    return versions


def inventory(root):
    """禁止链接、字节码及未列出的额外执行文件。"""
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink() or path.suffix == ".pyc":
            raise ValueError("发布包含链接或缓存代码")
        if path.is_file() and path != root / "release.json":
            result[path.relative_to(root).as_posix()] = sha256_file(path)
    return result


def freeze(plan, r):
    """冻结登记代码、依赖、入口与授权上界，冻结不授予任何发送权。"""
    rows = []
    for kind, name in (("strategy", plan.scope.strategy), ("hook", plan.hook)):
        if name:
            row = records(r.settings, DOMAINS[kind][1], names={name}).get(name)
            if not row:
                raise ValueError(f"未登记 {kind} {name}")
            rows.append(row)
    plugin = combine(r.settings, rows)["sha256"]
    dest = r.root / "releases"
    dest.mkdir(parents=True, exist_ok=True)
    src = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        stage = Path(tmp) / "package"
        needs_stream = plan.scope.broker == "alpaca" or (
            plan.gateway and plan.gateway.quotes == "alpaca_iex"
        )
        for item in [
            *SHARED,
            *(STREAM if needs_stream else ()),
            *(p.relative_to(src) for p in (src / "execution").glob("*.py")),
        ]:
            output = stage / "platform/qrs" / item
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src / item, output)
        shutil.copytree(
            snapshot_root(r.settings) / plugin,
            stage / "plugins",
            copy_function=shutil.copyfile,
        )
        head = dict(
            plan=plan.model_dump(mode="json"),
            plugin=plugin,
            files=inventory(stage),
            environment=environment(plan.scope.broker),
            resources=r.evidence(),
        )
        digest = hashlib.sha256(as_bytes(head)).hexdigest()
        atomic_json(stage / "release.json", head)
        if not (dest / digest).exists():
            stage.rename(dest / digest)
    verify(dest / digest, digest)
    return dict(
        directory=str(dest / digest),
        sha256=digest,
        plugin=plugin,
        resources=r.evidence(),
    )


def identity(folder: Path, digest: str):
    """用明确的发布摘要核准账户、资源和权限上界，不执行策略代码。"""
    path = folder / "release.json"
    if path.is_symlink():
        raise ValueError("发布清单不能是链接")
    manifest = read_json(path)
    if len(digest) != 64 or hashlib.sha256(as_bytes(manifest)).hexdigest() != digest:
        raise ValueError("发布清单与指定摘要不符")
    return Deployment.model_validate(manifest["plan"]), manifest


def verify(folder: Path, digest: str):
    """启动、执行策略或扩大交易许可前完整复核程序和环境。"""
    plan, manifest = identity(folder, digest)
    if inventory(folder) != manifest["files"]:
        raise ValueError("发布摘要、实际文件或插件不匹配")
    if environment(plan.scope.broker) != manifest["environment"]:
        raise ValueError("实际交易依赖与冻结不符")
    verify_plugin_snapshot(
        folder / "plugins/manifest.json", expected_digest=manifest["plugin"]
    )
    return plan, manifest


def entry(folder, kind, name):
    """在独立策略进程只装入已校验的本次登记入口。"""
    src = folder / "plugins/src"
    sys.path.insert(0, str(src))
    manifest = read_json(folder / "plugins/manifest.json")
    group = DOMAINS[kind][1]
    (item,) = [
        p for p in manifest["plugins"] if p["group"] == group and p["name"] == name
    ]
    result = metadata.EntryPoint(
        name=name, group=group, value=item["entrypoint"]
    ).load()
    if not Path(sys.modules[result.__module__].__file__).resolve().is_relative_to(src):
        raise RuntimeError("策略没有从本次发布载入")
    return result
