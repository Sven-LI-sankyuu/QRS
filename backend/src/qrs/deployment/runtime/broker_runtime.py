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

from qrs.brokers.orders.session import AccountOrderSession
from qrs.data.instruments.clock import SystemClock
from qrs.deployment.controls.kill_switch import deployment_kill_switch
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.storage.locking import ResourceBusy, exclusive_lock


class BrokerDeploymentSession(AccountOrderSession):
    """通用适配器会话，策略只需提交标准订单请求。"""

    def __init__(self, settings, manifest, broker=None, *, clock=None):
        """核对正式部署身份后装配券商及账户状态存储。"""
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
        digest = (
            snapshot.account_id
            if self.broker.adapter_id == "ibkr"
            else hashlib.sha256(snapshot.account_id.encode()).hexdigest()[:20]
        )
        if digest != self.manifest.account_digest:
            self.broker.disconnect()
            raise PermissionError("broker_account_identity_mismatch")
        self.observe()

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
                        publish=True,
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
        if self._writer is None:
            from qrs.deployment.controls.account_owner import writer_lock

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
        from qrs.deployment.controls.account_owner import writer_lock

        with writer_lock(self):
            try:
                self.connect()
                return self._cancel_recorded_orders()
            finally:
                self.disconnect()

    def _cancel_recorded_orders(self):
        """持锁连接后按账户提交回执核实归属与保护条款。"""
        from qrs.brokers.contracts import BrokerOrderStatus

        with closing(sqlite3.connect(self.database)) as db:
            sender = db.execute(
                "SELECT deployment,release FROM active_sender WHERE id=1"
            ).fetchone()
            if sender != (self.manifest.deployment_id, self.manifest.release_id):
                raise PermissionError("手工撤单需要当前账户发送者的发布清单")
            receipts = {}
            for (body,) in db.execute(
                "SELECT result FROM broker_submissions "
                "WHERE result IS NOT NULL ORDER BY rowid"
            ):
                row = BrokerOrderStatus.model_validate_json(body)
                receipts[row.order_id] = row
            results = []
            for order in self.broker.open_orders():
                owned = receipts.get(order.order_id)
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
        self.armed = self.shutdown_only = False
        if self._writer is not None:
            self._writer.__exit__(None, None, None)
            self._writer = None

    def disconnect(self):
        """退出即撤销当前进程授权。"""
        try:
            self.armed = False
            self.broker.disconnect()
            self._runtime_status()
        finally:
            self._disarm()
        directory = (
            self.settings.storage_root
            / "deployment_views"
            / self.manifest.deployment_id
        )
        if (directory / "latest.json").is_file():
            self.publish()

    def observe(
        self, *, statement_start=None, statement_end=None, snapshot=None, publish=False
    ):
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
        position_view = []
        for position in positions:
            spec = self.broker.symbol_spec(position.symbol)
            if position.market_price is not None:
                if position.valuation_currency != spec.currency:
                    raise ValueError("持仓账户估值与合约币种不符")
                price = position.market_price
                price_at = position.valuation_at
                value = (
                    position.market_value
                    if spec.currency == snapshot.currency
                    else None
                )
                valuation_source = "broker_account"
            else:
                quote = self.broker.latest_quote(position.symbol)
                price = quote.bid if position.quantity >= 0 else quote.ask
                price_at = quote.observed_at
                value = (
                    position.quantity * price * spec.contract_size
                    if spec.currency == snapshot.currency
                    else None
                )
                valuation_source = "broker_quote"
            exposure = (
                position.quantity * price * spec.contract_size
                if spec.currency == snapshot.currency
                else None
            )
            position_view.append(
                dict(
                    instrument_id=position.symbol,
                    position_id=position.position_id,
                    ownership="strategy" if scoped else "unknown",
                    quantity_unit="手" if spec.volume_unit == "lot" else "单位",
                    unrealized_pnl=float(position.unrealized_pnl)
                    if position.unrealized_pnl is not None
                    else None,
                    symbol=position.symbol,
                    quantity=float(position.quantity),
                    average_cost=float(position.average_price)
                    if position.average_price is not None
                    else None,
                    price=float(price),
                    price_at=price_at.isoformat(),
                    valuation_source=valuation_source,
                    currency=spec.currency,
                    multiplier=float(spec.contract_size),
                    market_value=float(value) if value is not None else None,
                    notional_exposure=float(exposure) if exposure is not None else None,
                    weight_percent=float(exposure / snapshot.equity * 100)
                    if exposure is not None and snapshot.equity
                    else None,
                )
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
                symbols=self.manifest.symbols,
                position_view=position_view,
                positions_complete=not scoped or full_inventory,
                positions=[r.model_dump(mode="json") for r in positions],
                open_orders=[r.model_dump(mode="json") for r in orders],
            ),
            sort_keys=True,
        )
        self.record_statements(entries)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO broker_observations VALUES (?,?)",
                (snapshot.observed_at.isoformat(), body),
            )
        self.check_account_risk(snapshot)
        self._runtime_status()
        if publish:
            self.publish()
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
        if self._writer is not None:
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
        body = json.dumps(
            dict(
                armed=self.armed,
                execute=self.armed,
                services={},
                broker_health=self.broker.health().model_dump(mode="json"),
                updated_at=self.clock.now().isoformat(),
            )
        )
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO broker_runtime_status VALUES (1,?)", (body,)
            )

    def publish(self):
        """复用既有部署历史与网页投影，缺少正式期初事实时明确失败。"""
        from qrs.deployment.observation.broker_observation import (
            publish_broker_observation,
        )

        return publish_broker_observation(self.settings, self.manifest.deployment_id)

    def _authorize_order(self, request, now):
        """每次发送前重新检查运行授权与维护窗口。"""
        protecting = request.reduce_only and request.order_type == "stop"
        if (not self.armed and not (self.shutdown_only and protecting)) or (
            not self.registry.permits_submission(self.manifest.deployment_id, now)
            and not protecting
        ):
            raise PermissionError("deployment_not_armed")
        expires = self.manifest.execution_policy.authorization_expires_at
        if expires is not None and now >= expires and not request.reduce_only:
            raise PermissionError("execution_authorization_expired")
        if (
            self.manifest.daily_restart_window
            and self.manifest.daily_restart_window.contains(now)
            and not request.reduce_only
        ):
            raise PermissionError("daily_restart_window")

    @property
    def execution_identity(self):
        """把实际策略与发布身份写入决策证据。"""
        return {
            "strategy_id": self.manifest.strategy_id,
            "release_id": self.manifest.release_id,
        }
