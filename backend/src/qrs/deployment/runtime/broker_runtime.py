"""将单一清单与标准券商绑定，统一执行账户核验、停单和发送前风险检查。

此会话由部署主循环调用，不新增常驻进程。新会话默认禁止下单，人工启用只在
当前进程有效，持久化账户风控基线和停单锁由原账户状态库保存。
"""

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from zoneinfo import ZoneInfo

from qrs.brokers.accounts.read_timing import measure_read
from qrs.brokers.orders.session import AccountOrderSession
from qrs.data.instruments.clock import SystemClock
from qrs.deployment.controls.kill_switch import deployment_kill_switch
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.storage.locking import ResourceBusy, exclusive_lock


class BrokerDeploymentSession(AccountOrderSession):
    """通用适配器会话，策略只需提交标准订单请求。"""

    def __init__(self, settings, manifest, broker=None, *, clock=None):
        """核对正式部署身份后装配券商及账户状态存储。"""
        self.session_grant = None
        self._recovering_transport = False
        self.shared_owner = None
        self._writer = None
        self.clock = clock or SystemClock()
        self.settings, self.manifest = settings, manifest
        manifest.validate_strategy(settings)
        self.registry = Deployments(settings)
        deployment = self.registry.get(manifest.deployment_id)
        self.timezone = ZoneInfo(deployment.timezone)
        if (
            deployment.strategy_id,
            deployment.environment,
            deployment.account_digest,
        ) != (manifest.strategy_id, manifest.environment, manifest.account_digest):
            raise ValueError("部署清单与登记身份不符")
        if broker is None and clock is not None and manifest.broker.kind == "paper_sim":
            broker = manifest.create_broker(settings, clock=self.clock)
        super().__init__(
            broker or manifest.create_broker(settings),
            clock=self.clock,
            limits=manifest.risk_limits,
            kill_switch=deployment_kill_switch(settings, manifest.deployment_id),
            timezone=self.timezone,
            authorize=self._authorize_order,
        )
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_observations "
                "(at TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_statement_entries "
                "(id TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )
            if "recorded_at" not in {
                row[1]
                for row in db.execute("PRAGMA table_info(broker_statement_entries)")
            }:
                db.execute(
                    "ALTER TABLE broker_statement_entries ADD COLUMN recorded_at TEXT"
                )
                db.execute(
                    "UPDATE broker_statement_entries SET recorded_at=?",
                    (self.clock.now().isoformat(),),
                )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_manifest_releases "
                "(release_id TEXT PRIMARY KEY, manifest_sha256 TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS broker_runtime_status "
                "(id INTEGER PRIMARY KEY, body TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS account_owner "
                "(id INTEGER PRIMARY KEY, binding TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS active_sender (id INTEGER PRIMARY KEY, "
                "deployment TEXT, release TEXT, journal TEXT, ledger TEXT)"
            )
            from qrs.deployment.definition.manifest import frozen_manifest

            original_digest = hashlib.sha256(
                json.dumps(manifest.model_dump(mode="json"), sort_keys=True).encode()
            ).hexdigest()
            digest = hashlib.sha256(
                json.dumps(frozen_manifest(manifest, settings), sort_keys=True).encode()
            ).hexdigest()
            row = db.execute(
                "SELECT manifest_sha256 FROM broker_manifest_releases "
                "WHERE release_id=?",
                (manifest.release_id,),
            ).fetchone()
            if row and row[0] not in {digest, original_digest}:
                raise ValueError("frozen_release_manifest_conflict")
            db.execute(
                "INSERT OR IGNORE INTO broker_manifest_releases VALUES (?,?)",
                (manifest.release_id, digest),
            )

        bind = getattr(self.broker, "bind_account_history", None)
        if bind is not None:
            bind(self.database, self.clock)

    def idle_decision_batch(self, since):
        """只在已核实组合空闲且适配器能提供一致截面时复用同轮事实。"""
        from qrs.brokers.accounts.read_timing import measure_read

        read = getattr(self.broker, "decision_batch", None)
        if not callable(read):
            return None
        with measure_read("idle_decision_batch"):
            return read(since, self.clock)

    def connect(self, *, receiving=False):
        """连接后验证账户摘要，新会话保持禁止下单。"""
        if self._writer is not None:
            raise RuntimeError("请先关闭已启用的账户会话")
        self.armed = False
        ledger = self.manifest.broker.parameters.get("database")
        if ledger:
            from pathlib import Path

            with closing(sqlite3.connect(self.database)) as db:
                active = db.execute(
                    "SELECT ledger FROM active_sender WHERE id=1"
                ).fetchone()
            if active:
                state = Path(ledger).stat()
                if not receiving and f"{state.st_dev}:{state.st_ino}" != active[0]:
                    raise PermissionError("模拟账本与活动账户绑定不符")
        self.broker.connect()
        snapshot = self.broker.account_snapshot()
        from qrs.brokers.accounts.ownership import account_digest

        digest = account_digest(self.broker, snapshot)
        if digest != self.manifest.account_digest:
            self.broker.disconnect()
            raise PermissionError("broker_account_identity_mismatch")
        self.observe()

    def reconnect_carry(self, original, specs):
        """保持原主机和账户写锁，只替换已经完全释放的模拟盘通信连接。"""
        from qrs.brokers.accounts.ownership import account_digest

        if not (
            self._recovering_transport
            and self._writer is not None
            and self.shared_owner is None
            and self.armed
            and not self.shutdown_only
            and not self.kill_switch.blocked
            and self.manifest.environment == "paper"
            and self.manifest.broker.kind == "ibkr"
            and self.manifest.execution_policy.cycle_sessions
        ):
            raise PermissionError("隔夜重连不具备原账户写锁、周期或许可")
        fresh = self.manifest.create_broker(self.settings)
        if not fresh.same_carry(original):
            raise PermissionError("隔夜重连身份或原客户号不符")
        self.broker = fresh
        fresh.bind_account_history(self.database, self.clock)
        fresh.connect()
        if (
            account_digest(fresh, fresh.account_snapshot())
            != self.manifest.account_digest
        ):
            raise PermissionError("隔夜重连账户身份变化")
        fresh.verify_carry_contracts(original, specs)

    def _retry_allowed(self):
        """仅由持续观察安排和已核实的账户决定可否再读，永不改变停单。"""
        from qrs.deployment.observation.observation_duty import duties, frozen_observer

        config = self.manifest
        if (
            self.armed
            or self._writer is not None
            or not config.observation_only
            or config.execution_policy.allow_order_submission
        ):
            return False
        name = config.deployment_id
        matches = [
            row
            for spec, row in duties(self.settings, name).values()
            if spec.observation_release == config.release_id
        ]
        if (
            len(matches) != 1
            or not matches[0]
            or matches[0]["desired_state"] != "running"
        ):
            return False
        frozen_observer(self.settings, self.registry.get(name), config.release_id)
        try:
            self.require_known_outcomes()
        except PermissionError:
            return False
        return True

    def run_observer(
        self,
        output,
        *,
        once=False,
        statement_start=None,
        statement_end=None,
        wait=None,
        monotonic=None,
    ):
        """由观察会话独占连续失败预算，完整发布才重置，进程退出仍由管家锁定。"""
        import time
        from datetime import timedelta

        from qrs.storage.atomic import atomic_json

        wait = wait or time.sleep
        monotonic = monotonic or time.monotonic
        config = self.manifest
        failures = 0
        deadline = None
        connected = verified = False
        mode = reason = None
        last = None
        evidence = (
            self.registry.directory(config.deployment_id)
            / "observation-attempts"
            / (config.release_id + ".json")
        )

        def record(state, reason=None, delay=0):
            """保存读取尝试事实，不刷新账本时刻或覆盖账户发布。"""
            now = self.clock.now()
            atomic_json(
                evidence,
                dict(
                    state=state,
                    at=now.isoformat(),
                    last_success=last,
                    attempts=failures,
                    reason=reason,
                    next_attempt=(now + timedelta(seconds=delay)).isoformat()
                    if delay
                    else None,
                ),
            )

        try:
            startup = monotonic() + 120
            while True:
                if failures and (monotonic() >= deadline or not self._retry_allowed()):
                    record(
                        "exhausted" if monotonic() >= deadline else "stopped", reason
                    )
                    raise RuntimeError("只读核验期限或观察责任已结束")
                try:
                    if not connected:
                        if mode == "reconnect":
                            self.broker.disconnect()
                            prior = self.broker
                            self.broker = config.create_broker(self.settings)
                            if not self.broker.same_observer(prior):
                                raise PermissionError("只读重连的账户或连接身份变化")
                            self.broker.bind_account_history(self.database, self.clock)
                            self._instrument_batch = None
                        enable = getattr(self.broker, "begin_observation", None)
                        if (
                            enable
                            and not once
                            and config.observation_only
                            and not config.execution_policy.allow_order_submission
                        ):
                            enable()
                        self.connect()
                        connected = verified = True
                    result = self.observe(
                        statement_start=statement_start,
                        statement_end=statement_end,
                    )
                except (TimeoutError, ConnectionError, RuntimeError) as error:
                    if once or getattr(error, "outcome_unknown", False):
                        raise
                    if (
                        not verified
                        and config.broker.headless is not None
                        and isinstance(error, ConnectionError)
                        and monotonic() < startup
                    ):
                        wait(1)
                        continue
                    classify = getattr(self.broker, "observation_recovery", None)
                    mode = classify(error) if classify and verified else None
                    if mode not in {"read", "reconnect"} or not self._retry_allowed():
                        if failures:
                            failures += 1
                            record(
                                "exhausted", type(error).__name__ + " / non_retryable"
                            )
                        raise
                    if not connected:
                        mode = "reconnect"
                    if mode == "reconnect":
                        connected = False
                    failures += 1
                    if deadline is None:
                        deadline = monotonic() + 300
                    reason = type(error).__name__ + " / " + mode
                    if failures >= 10 or monotonic() + 30 >= deadline:
                        record("exhausted", reason)
                        raise
                    record("waiting", reason, 30)
                    wait(30)
                    continue
                last = result["account"]["observed_at"]
                if failures:
                    record("observed")
                mode = deadline = None
                failures = 0
                output(result)
                if once:
                    return
                if (
                    self.settings is not None
                    and config.observation_only
                    and not config.execution_policy.allow_order_submission
                ):
                    from qrs.deployment.observation.observation_duty import (
                        verify_instruments,
                    )

                    verify_instruments(self, monotonic)
                wait(config.observation.poll_seconds)
        except (PermissionError, ValueError) as error:
            if failures:
                record("exhausted", type(error).__name__ + " / verification")
            raise
        finally:
            self.disconnect()

    def start_preview(self, *, confirm, recover):
        """只读演练独占空模拟账本与日志，不登记或启用发送者。"""
        from qrs.brokers.accounts.ownership import writer_lock
        from qrs.deployment.controls.session_inputs import current_session

        manifest = self.manifest
        if (
            confirm is not True
            or manifest.execution_policy.allow_order_submission
            or not manifest.execution_policy.session_scoped
            or not manifest.deployment_hook
            or manifest.broker.kind != "paper_sim"
            or self.broker.adapter_id != "paper_sim"
            or not self.registry.permits_submission(
                manifest.deployment_id, self.clock.now()
            )
            or self.kill_switch.status().state == "halted"
            or self.shared_owner is not None
        ):
            raise PermissionError("无发送演练需要独占的本地时段授权")
        writer = writer_lock(self)
        writer.__enter__()
        self._writer = writer
        with closing(sqlite3.connect(self.database)) as db:
            if (
                db.execute("SELECT 1 FROM active_sender").fetchone()
                or self.broker.positions()
                or self.broker.order_history()
            ):
                raise PermissionError("无发送演练要求独立空账本")
        self.session_grant = current_session(self)
        recover(manifest.release_id, False)

    def arm(
        self, *, confirm: bool, switch_from=None, recover=None, shutdown_pending=None
    ):
        """人工启用要求当前会话、活动部署、执行合同与账户锁全部通过。"""
        if (
            confirm is not True
            or not self.manifest.execution_policy.allow_order_submission
            or self.manifest.observation_only
            or not self.broker.health().healthy
        ):
            raise PermissionError("deployment_not_executable")
        from qrs.deployment.releases.maturity import require_admitted

        require_admitted(self.settings, self.manifest)
        if (
            self.manifest.broker.kind == "mt5"
            and not self.manifest.native_model_sha256
            and self.shared_owner is None
        ):
            raise PermissionError("MT5 组合策略须经受管账户提交")
        if self.shared_owner is not None:
            if (
                not self.shared_owner.writer_held
                or self.shared_owner.broker is not self.broker
            ):
                raise PermissionError("账户发送者已退出")
        elif self._writer is None:
            from qrs.brokers.accounts.ownership import writer_lock

            writer = writer_lock(self)
            writer.__enter__()
            self._writer = writer
        try:
            from qrs.deployment.controls.account_owner import settled

            with closing(sqlite3.connect(self.database)) as db, db:
                dep, release = self.manifest.deployment_id, self.manifest.release_id
                active = db.execute(
                    "SELECT deployment, release, journal, ledger "
                    "FROM active_sender WHERE id=1"
                ).fetchone()
                ledger = self.manifest.broker.parameters.get("database", "")
                if ledger:
                    from pathlib import Path

                    stat = Path(ledger).stat()
                    ledger = f"{stat.st_dev}:{stat.st_ino}"
                if active and (active[0] != dep or active[3] != ledger):
                    raise PermissionError("账户发送者或模拟账本与已绑定状态不符")
                switching = active is not None and active[1] != release
                if switching and (switch_from != active[1] or recover is None):
                    raise PermissionError("切换须指定原活动发布并核对检查点")
                if switch_from and not switching:
                    raise ValueError("预期交出的发布与当前发布不符")
                journal = active[2] if active else release
                if recover and active:
                    path = self.registry.directory(dep) / "journals" / journal
                    if not (path / "events.sqlite3").is_file():
                        raise ValueError("活动发布的持续日志缺失")
                state = self.registry.control(dep)["state"]
                self.shutdown_only = bool(
                    active
                    and not switching
                    and recover
                    and shutdown_pending
                    and shutdown_pending(journal)
                )
                if self.shutdown_only:
                    if state not in {"active", "paused"}:
                        raise PermissionError("deployment_not_executable")
                    self.kill_switch.halt("unfinished_strategy_shutdown")
                    self.require_known_outcomes()
                else:
                    expiry = self.manifest.execution_policy.authorization_expires_at
                    if (
                        state != "active"
                        or self.kill_switch.status().state == "halted"
                        or expiry
                        and self.clock.now() >= expiry
                    ):
                        raise PermissionError("deployment_not_executable")
                if (
                    self.manifest.execution_policy.session_scoped
                    and not self.shutdown_only
                ):
                    from qrs.deployment.controls.session_inputs import current_session

                    if switching or not recover or self.shared_owner is not None:
                        raise PermissionError("模拟时段必须由同一原生发布独占运行")
                    self.require_known_outcomes()
                    self.session_grant = current_session(self)
                if switching:
                    settled(self, db)
                if recover:
                    recover(journal, switching)
                db.execute(
                    "INSERT OR REPLACE INTO active_sender VALUES(1,?,?,?,?)",
                    (dep, release, journal, ledger),
                )
            self.armed = not self.shutdown_only
            self._runtime_status()
        except BaseException:
            self._disarm()
            raise

    def cancel_working_orders(self):
        """手工停机只撤当前发送者已登记的普通票，保护条款取自本地原始请求。"""
        from qrs.brokers.accounts.ownership import writer_lock

        with writer_lock(self):
            try:
                self.connect()
                return self._cancel_recorded_orders()
            finally:
                self.disconnect()

    def _cancel_recorded_orders(self):
        """持锁连接后按账户提交回执核实归属与保护条款。"""
        from qrs.brokers.orders.identity import OrderBook

        with closing(sqlite3.connect(self.database)) as db:
            sender = db.execute(
                "SELECT deployment,release FROM active_sender WHERE id=1"
            ).fetchone()
            if sender != (self.manifest.deployment_id, self.manifest.release_id):
                raise PermissionError("手工撤单需要当前账户发送者的发布清单")
            book = OrderBook(db)
            results = []
            for order in self.broker.open_orders():
                client = book.roots.get(order.request.client_order_id)
                if client is None or client not in book.tickets[order.order_id]:
                    continue
                owned = book.current[client]
                if owned is None or (
                    owned.request.reduce_only and owned.request.order_type == "stop"
                ):
                    continue
                current = self.order_status(order.order_id, owned.request)
                if current.state in {"open", "partially_filled"}:
                    self.cancel_order(order.order_id, request=owned.request)
                    terminal = self.order_status(order.order_id, owned.request)
                    if terminal.state not in {"filled", "canceled", "rejected"}:
                        raise ValueError("普通挂单仍缺少权威撤单终态")
                    results.append(terminal)
            return results

    def _disarm(self):
        """归还当前进程持有的账户锁，清除内存授权。"""
        self.session_grant = None
        self.armed = self.shutdown_only = False
        if self._writer is not None:
            self._writer.__exit__(None, None, None)
            self._writer = None

    def disconnect(self):
        """退出即撤销当前进程授权。"""
        try:
            self.armed = False
            if self.shared_owner is None:
                self.broker.disconnect()
            self._runtime_status()
        finally:
            self._disarm()

    def observe(self, *, statement_start=None, statement_end=None, snapshot=None):
        """保存真实账户观察，全部流水先核验冲突再原子提交。"""
        if (statement_start is None) != (statement_end is None):
            raise ValueError("流水观察必须同时指定起止边界")
        scoped = self.broker.capabilities().positions_scoped
        inventory = getattr(self.broker, "risk_inventory", None)
        # 只读观察可用整户核对接口。仅查策略所属票据时不能声明整户空仓。
        full_inventory = (
            scoped and self.manifest.observation_only and callable(inventory)
        )
        batch = getattr(self.broker, "observation_snapshot", None)
        if snapshot is None and not scoped and callable(batch):
            snapshot, positions, orders = batch()
        else:
            snapshot = snapshot or self.broker.account_snapshot()
            if full_inventory:
                positions, orders = inventory()
            else:
                positions = self.broker.positions()
                orders = self.broker.open_orders()
        return self._record_observation(
            snapshot,
            positions,
            orders,
            scoped=scoped and not full_inventory,
            full_inventory=full_inventory,
            statement_start=statement_start,
            statement_end=statement_end,
        )

    def record_ordinary(self, batch, *, scheduled=None):
        """普通通知或无决策的到期巡查只落账一次，不能使用到期前或上轮的截面。"""
        from datetime import datetime

        if (
            not callable(getattr(type(self.broker), "take_observation_proof", None))
            or self.broker.capabilities().positions_scoped
        ):
            return None
        proof = self.broker.take_observation_proof(batch)
        if proof is None:
            return None
        if scheduled is not None:
            fields = (
                "account",
                "positions",
                "orders",
                "executions",
                "completed_orders",
            )
            if (
                batch[2]
                or not all(proof.get(key) is True for key in fields)
                or not proof.get("currencies")
                or sorted(batch[0].cash_by_currency or {}) != proof["currencies"]
                or not scheduled
                <= datetime.fromisoformat(proof["started_at"])
                <= datetime.fromisoformat(proof["completed_at"])
                <= self.clock.now()
            ):
                return None
        self._record_observation(
            *batch,
            scoped=False,
            full_inventory=False,
            statement_start=None,
            statement_end=None,
        )
        return proof

    def poll_observation(self):
        """仅用于可核验全账户的普通巡查，不改变决策或发送所需的账户读取。"""
        if self.broker.capabilities().positions_scoped:
            raise ValueError("局部持仓不可发布为整户")
        for item in self.broker.poll_observation():
            if item is None:
                yield None
                continue
            batch, coverage = item
            self._record_observation(
                *batch,
                scoped=False,
                full_inventory=False,
                statement_start=None,
                statement_end=None,
            )
            yield coverage
            return
        raise ValueError("整户观察未产生完整回执")

    def _record_observation(
        self,
        snapshot,
        positions,
        orders,
        *,
        scoped,
        full_inventory,
        statement_start,
        statement_end,
    ):
        """仅在所有屏障完成后保存整户事实和风险检查。"""
        from qrs.brokers.accounts.valuation import valued_positions

        position_view = valued_positions(
            self.broker, snapshot, positions, scoped=scoped
        )
        entries = (
            self.broker.fetch_statement_entries(statement_start, statement_end)
            if statement_start is not None and statement_end is not None
            else []
        )
        body = json.dumps(
            dict(
                account=snapshot.model_dump(mode="json"),
                release_id=self.manifest.release_id,
                observer_pid=os.getpid() if self.manifest.observation_only else None,
                symbols=getattr(self, "contract_symbols", self.manifest.symbols),
                position_view=position_view,
                positions_complete=not scoped or full_inventory,
                positions=[r.model_dump(mode="json") for r in positions],
                open_orders=[r.model_dump(mode="json") for r in orders],
            ),
            sort_keys=True,
        )
        with measure_read("observation_statements"):
            self.record_statements(entries)
        # 仅终身持有账户写锁的执行者可以合并。观察器仍须单独竞争写锁。
        status = None
        if self._writer is not None:
            with measure_read("observation_runtime_prepare"):
                status = self._runtime_body()
        with closing(sqlite3.connect(self.database)) as db, db:
            with measure_read("observation_writer_wait"):
                db.execute("BEGIN IMMEDIATE")
            with measure_read("observation_commit"):
                prior = db.execute(
                    "SELECT body FROM broker_observations WHERE at=?",
                    (snapshot.observed_at.isoformat(),),
                ).fetchone()
                if (
                    prior
                    and prior[0] != body
                    and self.manifest.broker.kind != "paper_sim"
                ):
                    raise ValueError("同一账户时刻存在冲突快照")
                db.execute(
                    "INSERT OR REPLACE INTO broker_observations VALUES (?,?)",
                    (snapshot.observed_at.isoformat(), body),
                )
                if status is not None:
                    with measure_read("observation_runtime_write"):
                        self._put_runtime_status(db, status)
                db.commit()
        with measure_read("observation_risk"):
            self.check_account_risk(snapshot)
        if status is None:
            with measure_read("observation_runtime"):
                self._runtime_status()
        return json.loads(body)

    def record_statements(self, entries):
        """在原生回调前持久保存已取得的权威流水，不连接通知库或物理渠道。"""
        with closing(sqlite3.connect(self.database)) as db, db:
            for row in entries:
                content = row.model_dump_json()
                previous = db.execute(
                    "SELECT body FROM broker_statement_entries WHERE id=?",
                    (row.entry_id,),
                ).fetchone()
                if previous and previous[0] != content:
                    raise ValueError("券商权威流水冲突")
                db.execute(
                    "INSERT OR IGNORE INTO broker_statement_entries "
                    "(id,body,recorded_at) VALUES (?,?,?)",
                    (row.entry_id, content, self.clock.now().isoformat()),
                )

    def _runtime_status(self):
        """发布当前进程的真实启用和连接状态，不延长账户事实时间。"""
        if (
            self._writer is not None
            or self.shared_owner is not None
            and self.shared_owner.writer_held
        ):
            self._write_runtime_status()
            return
        try:
            with exclusive_lock(self.database.with_suffix(".writer.lock")):
                self._write_runtime_status()
        except ResourceBusy:
            # 观察连接可以更新行情和对账，账户写者独占下单状态。
            return

    def _write_runtime_status(self):
        """在账户写锁内提交当前进程实际掌握的状态。"""
        body = self._runtime_body()
        with closing(sqlite3.connect(self.database)) as db, db:
            self._put_runtime_status(db, body)

    def _runtime_body(self):
        """在取得数据库事务前采集连接状态，禁止在写锁内等待券商。"""
        return json.dumps(
            dict(
                armed=self.armed,
                execute=self.armed,
                services={},
                broker_health=self.broker.health().model_dump(mode="json"),
                updated_at=self.clock.now().isoformat(),
            )
        )

    @staticmethod
    def _put_runtime_status(db, body):
        """使用调用方持有的事务发布运行状态，不另开连接。"""
        db.execute("INSERT OR REPLACE INTO broker_runtime_status VALUES (1,?)", (body,))

    def submit_confirmed_exit(self, request, *, operator, confirm=False):
        """在原发送锁内核量。盈透模拟市价结清，独立夜盘仅允许窗口内单股限价退出。"""
        now = self.clock.now()
        control = self.registry.control(self.manifest.deployment_id)
        gate = self.kill_switch.epoch, self.kill_switch.sequence()
        night = getattr(self.broker, "overnight", None)
        limit_exit = (
            self.broker.adapter_id == self.manifest.broker.kind == "alpaca"
            and night is not None
            and request.order_type == "limit"
            and request.quantity == night.max_quantity == 1
            and request.symbol in night.symbols
            and request.submit_before is not None
            and night.start <= now < request.submit_before <= night.end
            and night.end == self.manifest.execution_policy.authorization_expires_at
        )
        if not (
            confirm is True
            and operator.strip()
            and self.shutdown_only
            and not self.armed
            and self._writer is not None
            and self._confirmed_exit is None
            and self.manifest.environment == "paper"
            and (
                limit_exit
                or self.broker.adapter_id == "ibkr"
                and request.order_type == "market"
            )
            and self.kill_switch.status().state == "halted"
            and control["state"] == "paused"
            and request.symbol in self.manifest.symbols
            and request.symbol not in self.limits.allocation_excluded_symbols
            and request.side == "sell"
            and request.reduce_only
            and request.time_in_force == "day"
            and not request.replaces_order_id
            and not request.original_client_id
            and not request.condition
            and not request.position_id
            and request.submit_before
            and 0 < (request.submit_before - now).total_seconds() <= 60
        ):
            raise PermissionError("人工结清需要原模拟部署持锁停单和限时确认")
        self.require_known_outcomes()
        if limit_exit:
            positions, orders = self.broker.positions(), self.broker.open_orders()
            if len(positions) != 1 or orders:
                raise PermissionError("独立夜盘结清要求仅一笔净仓且无活动委托")
        else:
            _, positions, orders = self.broker.portfolio_snapshot()
        if [p.quantity for p in positions if p.symbol == request.symbol] != [
            request.quantity
        ] or any(o.request.symbol == request.symbol for o in orders):
            raise PermissionError("净仓或活动委托改变，禁止按旧数量结清")
        if not limit_exit:
            self.broker.require_portfolio_current()
        self.kill_switch.permit(gate, reduction=True)
        self._exit_revision = control["revision"], gate
        self._confirmed_exit = request
        try:
            return self.submit_order(request, allow_halted_reduction=True)
        finally:
            self._confirmed_exit = None
            self._exit_revision = None

    def _authorize_order(self, request, now):
        """每次发送前重新检查运行授权与维护窗口。"""
        if getattr(self, "_recovering_transport", False):
            raise PermissionError("隔夜重连尚未核清，禁止发送")
        if not self.manifest.execution_policy.allow_order_submission:
            raise PermissionError("无发送权限")
        protecting = request is getattr(self, "_protecting_request", None)
        if request is self._confirmed_exit:
            control = self.registry.control(self.manifest.deployment_id)
            revision, gate = self._exit_revision
            self.kill_switch.permit(gate, reduction=True)
            if (
                self._writer is None
                or not self.shutdown_only
                or self.armed
                or self.kill_switch.status().state != "halted"
                or control["state"] != "paused"
                or control["revision"] != revision
                or now >= request.submit_before
            ):
                raise PermissionError("人工结清授权或停单状态已改变")
            protecting = True
        policy = self.manifest.execution_policy
        if (not self.armed and not (self.shutdown_only and protecting)) or (
            not protecting
            and not policy.cycle_sessions
            and not self.registry.permits_submission(self.manifest.deployment_id, now)
        ):
            raise PermissionError("deployment_not_armed")
        if policy.cycle_sessions and request is not self._confirmed_exit:
            from qrs.deployment.controls.session_inputs import _path, checked_cycle
            from qrs.io import read_json

            grant = self.session_grant
            if (
                not grant
                or getattr(self, "verified_contracts", None)
                and request.symbol not in self.verified_contracts
                or grant["cycle"]
                != checked_cycle(
                    self.registry,
                    self.manifest,
                    switch=self.kill_switch,
                    submit_at=None if protecting else now,
                )
                or grant
                != read_json(
                    _path(self.registry, self.manifest, grant["terms"]["session"])
                )
            ):
                raise PermissionError("周期授权或当日绑定已改变")
        if policy.session_scoped and not protecting:
            from datetime import datetime

            grant = self.session_grant
            if not grant:
                raise PermissionError("未绑定模拟时段")
            terms = grant["terms"]
            if not (
                datetime.fromisoformat(terms["opened"])
                <= now
                < datetime.fromisoformat(terms["closed"])
            ) or (
                not request.reduce_only
                and request.symbol not in terms["revision"]["symbols"]
            ):
                raise PermissionError("订单超出模拟时段或当日标的")
        expires = self.manifest.execution_policy.authorization_expires_at
        if request is self._confirmed_exit:
            return
        protection_end = self.manifest.execution_policy.protection_expires_at
        if protecting and protection_end is not None:
            expires = protection_end
        if expires is not None and now >= expires:
            raise PermissionError("execution_authorization_expired")
        if (
            self.manifest.daily_restart_window
            and self.manifest.daily_restart_window.contains(now)
        ):
            raise PermissionError("daily_restart_window")

    @property
    def execution_identity(self):
        """把实际策略与发布身份写入决策证据。"""
        return {
            "strategy_id": self.manifest.strategy_id,
            "release_id": self.manifest.release_id,
        }
