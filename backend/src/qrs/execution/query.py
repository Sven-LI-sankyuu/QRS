"""账户单向只读查询。只从已提交批次重建，无注册、网关或控制依赖。"""

import os
from pathlib import Path

from qrs.storage.locking import require_isolation

from .journal import Journal, cursor_path
from .ledger import Ledger
from .release import identity


def view(a):
    """显式分开最后核实、健康、权限、持仓和未决动作。"""
    if a.snapshot is None:
        raise ValueError("账户建账不完整")
    return dict(
        as_of=a.at,
        account=a.scope.account[:6],
        broker=a.scope.broker,
        release=a.release,
        strategy=a.scope.strategy,
        revision=a.epoch,
        mode=a.mode,
        reason=a.reason,
        paused=a.paused,
        all_stopped=a.all_stopped,
        matched=a.trusted,
        snapshot_at=a.snapshot.at,
        equity=a.snapshot.equity,
        cash=a.cash,
        broker_cash=a.snapshot.cash,
        settled=a.settled if a.trusted else None,
        cash_unit=a.cash_unit,
        cash_span=a.cash_span,
        positions=a.net(),
        budget=a.budget(),
        sequence=a.store.sequence,
        fills=len(a.fills),
        fees=len(a.fees),
        unpriced_fees=sorted(a.fills.keys() - a.fees.keys()),
        unassigned_fees=sorted(a.unassigned_fees),
        quantity_review=dict(a.quantity_review),
        feedback={
            k: dict(total=len(v.items), consumed=v.cursor, input=v.last_input)
            for k, v in a.feedback.items()
        },
        holdings=[
            dict(
                owner=lot.owner,
                symbol=lot.symbol,
                basis=lot.basis,
                quantity=lot.qty,
                stop=lot.stop,
                confirmed=a.amounts(lot.owner, lot.symbol)[1],
                potential_sell=a.amounts(lot.owner, lot.symbol)[0],
                revoked=lot.revoked,
                gap=lot.gap_qty,
                waiting=a.waiting.get((lot.owner, lot.symbol)) if lot.gap_qty else None,
                resolution=a.protection_resolution(lot),
                since=lot.gap_at,
                send_before=lot.send_before(lot.gap_at) if lot.gap_at else None,
                deadline=lot.gap_deadline,
            )
            for lot in a.positions.values()
            if lot.qty or lot.gap_qty
        ],
        pending=[
            dict(
                ref=o.initial.ref,
                ticket=o.ticket,
                owner=o.owner,
                quantity=o.reserved,
                unknown=o.pending.action if o.pending else None,
                confirming=o.confirming,
                filled=o.filled,
                expiry_failures=o.expiry_failures,
                retry_cancel_at=o.retry_cancel_at,
                report=o.report,
            )
            for o in a.working()
        ],
        proposals=list(a.proposals),
        written=len(a.writes),
    )


def read(path):
    """只读连接与发送者无共享互斥锁。"""
    db = Journal(path, readonly=True)
    try:
        return view(Ledger(db))
    finally:
        db.close()


class Reader:
    """长驻消费者在自己的进程中归约新增批次。查询失败须丢弃该视图，不能沿用旧成功结果。"""

    def __init__(self, settings, path: Path, projection=Ledger):
        """每个读者单独持有只读描述符，不打开控制端点，也不使用发送锁。"""
        self.settings = settings
        self.root = settings.storage_root / "execution"
        self.path = path
        require_isolation(self.root, [path, cursor_path(path)])
        self.store = Journal(path, readonly=True)
        self.release = self.book = None
        self.projection = projection

    def close(self):
        """只释放本读者的描述符。"""
        self.store.close()

    def refresh(self):
        """每次轮询只读到开始时的提交位置。换版时核对原账和冻结账户。"""
        db = self.store
        if not os.path.samestat(
            os.fstat(db.fd), self.path.stat()
        ) or not os.path.samestat(os.fstat(db.cursor), cursor_path(self.path).stat()):
            raise ValueError("观察期间账户文件被替换")
        if self.book is None:
            self.book = self.projection(db)
        else:
            for batch in db.follow():
                self.book.restore(batch)
        a = self.book
        if not a.snapshot or not a.release:
            raise ValueError("账户建账未完整提交")
        if self.release != a.release:
            manifest = self.root / "releases" / a.release / "release.json"
            require_isolation(self.root, [manifest])
            # 摘要仍验原清单。权限按同一合同解释，旧发布缺省的底仓窗口保持关闭。
            plan, document = identity(manifest.parent, a.release)
            resources = document["resources"]
            if (
                resources["ledger"] != str(self.path)
                or self.path
                != self.root
                / "accounts"
                / a.scope.broker
                / a.scope.account
                / "account.journal"
                or a.scope != plan.scope
            ):
                raise ValueError("只读来源与已登记账户不一致")
            self.release = a.release
            self.name = plan.name
        return a
