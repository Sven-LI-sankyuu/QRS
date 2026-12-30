"""无需策略的账户会话。复用券商连接、唯一写锁、风控、原单与停单账本。"""

import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.brokers.accounts.ownership import _transfer_locked, account_digest, writer_lock
from qrs.brokers.accounts.valuation import valued_positions
from qrs.brokers.configuration import BrokerConfiguration
from qrs.brokers.orders.identity import OrderBook
from qrs.brokers.orders.session import AccountOrderSession
from qrs.brokers.risk.limits import AccountRiskLimits
from qrs.brokers.risk.stop import KillSwitchStore
from qrs.data.instruments.clock import SystemClock
from qrs.io import read_yaml


class AccountProfile(BaseModel):
    """固定账户和许可。只读档案没有写入口，模拟和实盘使用独立身份。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    environment: Literal["paper", "live"]
    broker: BrokerConfiguration
    risk_limits: AccountRiskLimits
    timezone: str = "UTC"
    writable: bool = False
    expires_at: AwareDatetime
    history_start: AwareDatetime
    symbols: tuple[str, ...]
    quantity_limit: Decimal = Field(gt=0)
    operator: str = Field(min_length=1)

    @classmethod
    def read(cls, path):
        """只接受私有常规文件，原始配置与凭据均不写进回执。"""
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o077
        ):
            raise PermissionError("账户配置须为私有文件")
        profile = cls.model_validate(read_yaml(path))
        return profile.model_copy(
            update={"broker": profile.broker.resolve_paths(path.parent)}
        )


def verified_identity(broker, snapshot, expected):
    """以实际券商身份校验连接，别名不参与所有权计算。"""
    actual = account_digest(broker, snapshot)
    if not actual or actual != expected:
        raise PermissionError("broker_account_identity_mismatch")


class DirectAccount(AccountOrderSession):
    """账户进程拥有接收回报和写入的职责，不依赖部署、策略导入或网页。"""

    def __init__(self, settings, profile):
        """用正式账户目录建立唯一订单会话。"""
        self.settings, self.manifest = settings, profile
        self.clock = SystemClock()
        self.writer_held = False
        self.closing = False
        if profile.writable and (
            profile.broker.kind not in {"paper_sim", "ibkr", "alpaca", "mt5"}
            or profile.environment != "paper"
        ):
            raise PermissionError("独立写入尚未验收此券商或环境")
        database = (
            settings.storage_root
            / "broker_trading"
            / profile.environment
            / profile.account_digest
            / "state.sqlite3"
        )
        if profile.writable:
            profile.risk_limits.require_payment_support(profile.broker)
        broker = profile.broker.open(settings, profile.environment, profile.writable)
        if broker.adapter_id == "mt5":
            broker.history_start = profile.history_start
            if profile.writable and (
                not broker.contract
                or profile.symbols != (broker.contract.symbol,)
                or profile.risk_limits.allow_equity_short
            ):
                raise PermissionError("MT5 独立账户只接受单品种净多头模拟合同")
        if broker.adapter_id == "alpaca" and profile.writable:
            broker.require_open_session = True
        super().__init__(
            broker,
            clock=self.clock,
            limits=profile.risk_limits,
            kill_switch=KillSwitchStore(database),
            timezone=ZoneInfo(profile.timezone),
            authorize=self.authorize_account,
        )
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS account_owner(id INTEGER PRIMARY "
                "KEY,binding TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_statement_entries(id TEXT PRIMARY "
                "KEY,body TEXT NOT NULL,recorded_at TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_observations(at TEXT PRIMARY "
                "KEY,body TEXT NOT NULL)"
            )
        if hasattr(broker, "bind_account_history"):
            broker.bind_account_history(database, self.clock)

    def check_order(self, request, **kwargs):
        """明确退出允许直接使用限价，新增风险完整通过账户风控。"""
        from qrs.brokers.risk.limits import check_broker_order, check_limit_exit

        verified_identity(self.broker, kwargs["snapshot"], self.manifest.account_digest)
        if request.reduce_only and request.order_type == "limit":
            return check_limit_exit(
                request, self.broker, kwargs["snapshot"], self.limits, kwargs["now"]
            )
        return check_broker_order(request, **kwargs)

    def authorize_account(self, request, now):
        """用户指令受账户硬限额、时段和明确的许可范围约束。"""
        p = self.manifest
        if (
            not p.writable
            or self.closing
            or not self.armed
            or now >= p.expires_at
            or request.symbol not in p.symbols
            or request.quantity > p.quantity_limit
        ):
            raise PermissionError("账户操作超出授权")
        if self.broker.adapter_id == "mt5":
            if not (
                request.reduce_only
                and request.side == "sell"
                and request.position_id
                and request.order_type == "market"
            ):
                raise PermissionError("MT5 人工入口仅允许明确按票市价减仓")
            return
        if request.order_type != "limit":
            raise PermissionError("此入口只接受明确限价")

    def inventory(self):
        """同一连接读取真实持仓、全部可见挂单和余额。"""
        broker = self.broker
        if broker.adapter_id == "mt5":
            snapshot = broker.account_snapshot()
            verified_identity(broker, snapshot, self.manifest.account_digest)
            if self.manifest.writable:
                broker.symbol_spec(self.manifest.symbols[0])
                return snapshot, *broker.managed_inventory()
            return snapshot, *broker.risk_inventory()
        if callable(getattr(broker, "portfolio_snapshot", None)):
            snapshot, positions, orders = broker.portfolio_snapshot()
            broker.require_portfolio_current()
        else:
            snapshot = broker.account_snapshot()
            positions = broker.positions()
            orders = broker.open_orders()
        verified_identity(broker, snapshot, self.manifest.account_digest)
        if broker.capabilities().positions_scoped and not (
            broker.adapter_id == "paper_sim"
            and set(self.manifest.symbols) == set(broker.symbols)
        ):
            raise PermissionError("缺少整户持仓证据")
        return snapshot, positions, orders

    def reconcile(self):
        """原件收入当前账本。未核动作保留，重启不重发。"""
        at = self.clock.now()
        if self.manifest.history_start >= at:
            raise ValueError("账期尚未开始")
        entries = self.broker.fetch_statement_entries(self.manifest.history_start, at)
        snapshot, positions, orders = self.inventory()
        self.check_account_risk(snapshot)
        records = [v.model_dump(mode="json") for v in positions]
        active = [v.model_dump(mode="json") for v in orders]
        body = dict(
            account=snapshot.model_dump(mode="json"),
            positions=records,
            positions_complete=True,
            open_orders=active,
            observer_pid=None,
            symbols=self.manifest.symbols,
            release_id=None,
            position_view=valued_positions(
                self.broker, snapshot, positions, scoped=False
            ),
        )
        with closing(sqlite3.connect(self.database)) as db, db:
            for e in entries:
                raw = e.model_dump_json()
                old = db.execute(
                    "SELECT body FROM broker_statement_entries WHERE id=?",
                    (e.entry_id,),
                ).fetchone()
                if old and json.loads(old[0]) != json.loads(raw):
                    raise ValueError("成交原件冲突")
                db.execute(
                    "INSERT OR IGNORE INTO broker_statement_entries VALUES (?,?,?)",
                    (e.entry_id, raw, at.isoformat()),
                )
            db.execute(
                "INSERT INTO broker_observations VALUES (?,?)",
                (snapshot.observed_at.isoformat(), json.dumps(body, sort_keys=True)),
            )
        return dict(
            at=snapshot.observed_at.isoformat(),
            cash=str(snapshot.cash),
            equity=str(snapshot.equity),
            currency=snapshot.currency,
            positions={
                s: str(sum(p.quantity for p in positions if p.symbol == s))
                for s in {p.symbol for p in positions}
            },
            tickets=records,
            orders=active,
            entries=len(entries),
        )

    @contextmanager
    def connected(self, *, claim=False):
        """只允许在同主机同账本交接。启动时锁住新增风险，先恢复未结责任。"""
        if not self.manifest.writable:
            if claim:
                raise PermissionError("只读账户不可认领")
            self.broker.connect()
            try:
                self.inventory()
                yield self
            finally:
                self.broker.disconnect()
            return
        from contextlib import ExitStack

        with writer_lock(self, manage=claim), ExitStack() as handles:
            if claim:

                def check(account, db):
                    """在同一把写锁和同一连接下核对首次认领所需的整户事实。"""
                    handles.callback(account.broker.disconnect)
                    account.broker.connect()
                    account.require_known_outcomes()
                    if account.reconcile()["orders"]:
                        raise PermissionError("未结委托禁止首次认领")

                _transfer_locked(self, "claim", None, verify=check)
            # 保持空闲连接，避免反复回收预写日志。受理与回报仍各自提交。
            paths = [self.database]
            if self.broker.adapter_id == "paper_sim":
                paths.append(self.broker.database)
            for path in paths:
                anchor = handles.enter_context(closing(sqlite3.connect(path)))
                anchor.execute("SELECT count(*) FROM sqlite_master").fetchone()
            self.kill_switch.halt(
                "account_service_start", operator=self.manifest.operator
            )
            if not claim:
                handles.callback(self.broker.disconnect)
                self.broker.connect()
            try:
                self.reconcile()
                self.writer_held = True
                self.armed = True
                yield self
            finally:
                self.writer_held = False
                self.armed = False
                self.kill_switch.halt(
                    "account_service_exit", operator=self.manifest.operator
                )

    def verified_protection(self, *, allow_manual=False):
        """依据原单修改链与券商回读核对整户净量。已登记人工单仅在策略重连接时单独保留。"""
        _, positions, active = self.inventory()
        if not active:
            return {}
        with closing(sqlite3.connect(self.database)) as db:
            book = OrderBook(db)
            manual = (
                {
                    row[0]
                    for row in db.execute("SELECT client_id FROM broker_manual_actions")
                }
                if allow_manual
                else set()
            )
        held = {p.symbol: p.quantity for p in positions}
        covered = defaultdict(Decimal)
        result = {}
        for order in active:
            ticket = order.order_id
            root = book.resolve(ticket, client=order.request.client_order_id)
            current = book.current[root]
            req = current.request
            if current.order_id != ticket or not self._working_order(ticket, root, req):
                raise PermissionError("活动委托原票不符")
            verified = self.order_status(ticket, req)
            if (
                verified.state not in {"open", "partially_filled"}
                or verified.filled_quantity != order.filled_quantity
                or req.symbol not in self.manifest.symbols
            ):
                raise PermissionError("活动委托复核期间变化")
            if root in manual:
                continue
            if (
                not req.persistent_protection
                or verified.broker_status
                in {"submitted", "PendingSubmit", "PendingCancel", "ApiPending"}
                or self.broker.adapter_id == "ibkr"
                and verified.broker_status not in {"Submitted", "PreSubmitted"}
            ):
                raise PermissionError("账户未核清或保护尚未确认")
            left = req.quantity - verified.filled_quantity
            signed = left if req.side == "sell" else -left
            if left <= 0 or signed * held.get(req.symbol, 0) <= 0:
                raise PermissionError("保护余量或方向无效")
            covered[req.symbol] += signed
            result[ticket] = (root, verified)
        if any(held.get(symbol) != qty for symbol, qty in covered.items()):
            raise PermissionError("原保护已经变化，须核对成交和持仓")
        return result

    def enable(self, sequence, *, expected_epoch=None):
        """需当前操作员明确给出停止序号，核对期间发生任何新否决均拒绝恢复。"""
        if expected_epoch is None:
            expected_epoch = self.kill_switch.epoch
        self.require_known_outcomes()
        if (
            not self.armed
            or self.closing
            or self.clock.now() >= self.manifest.expires_at
        ):
            raise PermissionError("账户未核清或权限过期")

        original = self.reconcile()["orders"]
        if original:
            checked = self.verified_protection()
            if len(original) != len(checked) or any(
                item["order_id"] not in checked
                or Decimal(item["filled_quantity"])
                != checked[item["order_id"]][1].filled_quantity
                for item in original
            ):
                raise PermissionError("复核期间原保护发生变化")

        def guard(db, previous):
            """恢复不会覆盖较新的停单或恢复操作。"""
            if (
                self.closing
                or self.clock.now() >= self.manifest.expires_at
                or expected_epoch != self.kill_switch.epoch
                or previous.state != "halted"
                or sequence
                != db.execute(
                    "SELECT MAX(sequence) FROM deployment_kill_switch_events"
                ).fetchone()[0]
            ):
                raise PermissionError("停单序号已变更")

        return self.kill_switch.resume(
            confirm=True, operator=self.manifest.operator, guard=guard
        )
