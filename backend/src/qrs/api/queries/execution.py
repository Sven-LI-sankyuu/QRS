"""工作区账户只读目录。按独立账本增量追踪已提交事实，不查询网关、策略进程或控制口。"""

import atexit
import logging
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from decimal import Decimal
from functools import cache
from multiprocessing import get_context
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import AwareDatetime, BaseModel

from qrs.execution.contracts import Mode
from qrs.execution.query import Reader


class ManagedHolding(BaseModel):
    """按归属列出剩余量、已确认的保护及缺口时间。"""

    owner: str
    symbol: str
    quantity: int
    stop: Decimal | None
    protected: int
    revoked: bool
    gap: int
    since: AwareDatetime | None
    deadline: AwareDatetime | None


class ExecutionAccount(BaseModel):
    """展示最后接收事实及限制。账户记录的交易状态不能证明进程仍然在线。"""

    name: str
    broker: Literal["paper_sim", "ibkr", "alpaca"]
    environment: Literal["paper", "live"]
    release: str
    strategy: str
    revision: int
    sequence: int
    as_of: AwareDatetime
    snapshot_at: AwareDatetime
    matched: bool
    mode: Mode
    paused: bool
    all_stopped: bool
    cash: Decimal
    equity: Decimal
    spent: Decimal
    reserved: Decimal
    remaining: Decimal
    fee_hold: Decimal
    pending: int
    unknown: int
    fills: int
    unpriced_fees: int
    unassigned_fees: int
    holdings: list[ManagedHolding]


def summary(reader):
    """按同一个只读水位推导金额、在途和原仓，不传播原票号、账户摘要或操作者原文。"""
    a = reader.refresh()
    budget = a.budget()
    return ExecutionAccount(
        name=reader.name,
        broker=a.scope.broker,
        environment=a.scope.environment,
        release=a.release,
        strategy=a.scope.strategy,
        revision=a.epoch,
        sequence=a.store.sequence,
        as_of=a.at,
        snapshot_at=a.snapshot.at,
        matched=a.trusted,
        mode=a.mode,
        paused=a.paused,
        all_stopped=a.all_stopped,
        cash=a.cash,
        equity=a.snapshot.equity,
        spent=budget["spent"],
        reserved=budget["reserved"],
        remaining=budget["remaining"],
        fee_hold=budget["fee_hold"],
        pending=len(a.unsettled),
        unknown=sum(o.pending is not None for o in a.working()),
        fills=len(a.fills),
        unpriced_fees=sum(a.missing_fees.values()),
        unassigned_fees=len(a.unassigned_fees),
        holdings=[
            ManagedHolding(
                owner=p.owner,
                symbol=p.symbol,
                quantity=p.qty,
                stop=p.stop,
                protected=a.amounts(p.owner, p.symbol)[1],
                revoked=p.revoked,
                gap=p.gap_qty,
                since=p.gap_at,
                deadline=p.gap_deadline,
            )
            for p in a.positions.values()
            if p.qty or p.gap_qty
        ],
    )


class ExecutionDirectory(BaseModel):
    """不可读数量单列。损坏的单户账本不会伪装成空仓。"""

    accounts: list[ExecutionAccount]
    unavailable: int


@cache
def _views(settings) -> dict[Path, Reader]:
    """同一只读子进程按工作区复用已核实的账本前缀，正常退出时释放句柄。"""
    readers = {}

    def close():
        """释放仍在观察的账本。"""
        for reader in readers.values():
            reader.close()

    atexit.register(close)
    return readers


def _directory(settings, paths: set[Path], missing: int) -> ExecutionDirectory:
    """顺序核对本次目录，账户消失或原件异常时立即丢弃相应视图。"""
    readers = _views(settings)
    for path in readers.keys() - paths:
        readers.pop(path).close()
    values = []
    for path in sorted(paths):
        try:
            if path not in readers:
                readers[path] = Reader(settings, path)
            values.append(summary(readers[path]))
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            if path in readers:
                readers.pop(path).close()
            logging.getLogger(__name__).exception("账户只读核对失败")
            missing += 1
    return ExecutionDirectory(accounts=values, unavailable=missing)


class ExecutionQuery:
    """首次读到有账本的目录时启动一个只读进程，避免历史解码阻塞其他网页查询。"""

    def __init__(self):
        """每个网页应用只服务一份工作区，公网页面不触发账本查询。"""
        self.lock = Lock()
        self.worker: ProcessPoolExecutor | None = None
        self.known: set[Path] = set()

    def close(self):
        """随网页服务关闭读者，等待当前只读快照完成。"""
        with self.lock:
            if self.worker is not None:
                self.worker.shutdown()
                self.worker = None

    def directory(self, settings):
        """只提交本次看到的目录，已见账户缺失时持续显示未核实数量。"""
        with self.lock:
            root = settings.storage_root / "execution/accounts"
            try:
                brokers = list(root.iterdir())
            except FileNotFoundError:
                brokers = []
            paths = {
                folder / "account.journal"
                for broker in brokers
                if broker.is_dir()
                for folder in broker.iterdir()
                if folder.is_dir()
            }
            if self.worker is None:
                if not paths:
                    return ExecutionDirectory(accounts=[], unavailable=len(self.known))
                # 使用新解释器，避免继承网页的监听套接字与其他线程持有的锁。
                self.worker = ProcessPoolExecutor(1, mp_context=get_context("spawn"))
            self.known.update(paths)
            try:
                return self.worker.submit(
                    _directory, settings, paths, len(self.known - paths)
                ).result()
            except BrokenProcessPool:
                self.worker.shutdown()
                self.worker = None
                raise
