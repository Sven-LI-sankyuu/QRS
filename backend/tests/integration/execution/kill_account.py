"""独立故障进程。仅运行新建的本地模拟账户，在调用边界强杀本进程。"""

import os
import signal
import sys
from pathlib import Path


def run_test(root, target, stage):
    """用冻结目录内的实现插桩，禁用外部目标。"""
    if not target.is_relative_to(root / "storage/execution/releases"):
        raise ValueError("故障插桩必须在隔离工作区")
    sys.path.insert(0, str(target / "platform"))
    from qrs.execution.account import Account, Denied
    from qrs.execution.contracts import Fill
    from qrs.execution.journal import Journal
    from qrs.execution.paper import PaperLink
    from qrs.execution.service import run

    def abort(name):
        """标记边界后立即不可捕获地退出。"""
        if name == stage:
            print("BOUNDARY", name, flush=True)
            os.kill(os.getpid(), signal.SIGKILL)

    commit, write, receive = Journal.commit, PaperLink.write, Account.receive

    def committing(self, events, at):
        """在写前记录两侧及策略反馈尚未提交时注入。"""
        new = any(k == "intent" and d["command"].kind == "limit" for k, d in events)
        if new:
            abort("before_commit")
        if any(
            k == "checkpoint" and (d["evidence"] or {}).get("kind") == "Fill"
            for k, d in events
        ):
            abort("consumed")
        result = commit(self, events, at)
        if any(k == "control" and d["reason"] == "expiry_failed" for k, d in events):
            abort("expiry")
        if new:
            abort("before_wire")
        return result

    def writing(self, command, gate, wire):
        """对侧已经受理，账户尚未提交回执。"""
        if stage == "expiry" and command.source == "expiry":
            raise Denied("在建立连接前失败")
        write(self, command, gate, wire)
        abort("protected" if command.kind == "stop" else "accepted")

    def receiving(self, fact, raw=None):
        """逐笔已经到达，账户尚未提交本批事实。"""
        result = receive(self, fact, raw)
        if isinstance(fact, Fill):
            abort("filled")
        return result

    Journal.commit = committing
    PaperLink.write = writing
    Account.receive = receiving
    run(
        folder=target,
        digest=target.name,
        sandbox=root,
        external=None,
        action="claim",
        previous=None,
        operator="sample",
    )


if __name__ == "__main__":
    run_test(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3])
