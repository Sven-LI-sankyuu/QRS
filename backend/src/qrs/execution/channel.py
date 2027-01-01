"""本机独立进程的消息边界。只传 JSON，不解析可执行对象。"""

import socket
import threading
from time import monotonic_ns

from pydantic_core import from_json, to_json

_buffers = threading.local()


def pair():
    """每侧一个顺序消息端点，继承范围由调用进程显式指定。"""
    return socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)


def send(sock, value):
    """每个命令只写一次，超限直接失败。"""
    data = to_json(value)
    if sock.send(data) != len(data):
        raise OSError("消息未完整写出")


def receive(sock):
    """拒绝截断及空包。"""
    return incoming(sock)[1]


def incoming(sock):
    """在原始数据包完整抵达时打点，解析和验证耗时计入网关延迟。"""
    if not hasattr(_buffers, "packet"):
        _buffers.packet = bytearray(1 << 20)
    data = _buffers.packet
    size, _, flags, _ = sock.recvmsg_into([data])
    ns = monotonic_ns()
    if not size:
        raise EOFError("连接已关闭")
    if flags & socket.MSG_TRUNC:
        raise ValueError("账户消息超过单包容量")
    return ns, from_json(data[:size], allow_inf_nan=False)


def run_child(folder, mode, **config):
    """独立解释器只继承一个通信端点及必要的本地环境，不继承账户锁。"""
    import os
    import subprocess
    import sys
    import tempfile

    parent, child = pair()
    tmp = tempfile.TemporaryDirectory()
    from pathlib import Path

    cwd = Path(tmp.name)
    (cwd / ".vntrader").mkdir()
    args = [
        sys.executable,
        "-IB",
        "-c",
        """import sys
sys.path.insert(0,sys.argv[1])
from qrs.execution.channel import child_main
child_main()
""",
        str(folder / "platform"),
        str(child.fileno()),
        mode,
    ]
    with child:
        proc = subprocess.Popen(
            args,
            stdout=sys.stderr,
            pass_fds=(child.fileno(),),
            cwd=cwd,
            env={k: os.environ[k] for k in ("PATH", "LANG", "TZ") if k in os.environ}
            | {
                "HOME": str(cwd),
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "NO_PROXY": "*",
            },
        )
    proc.scratch = tmp
    try:
        parent.setblocking(False)
        send(parent, dict(folder=str(folder), **config))
    except Exception:
        if proc.poll() is None:
            proc.kill()
        close_child(proc, parent)
        raise
    parent.settimeout(40)
    return proc, parent


def child_main():
    """核实独立发布并按子进程职责打开唯一入口。"""
    import sys
    from pathlib import Path

    from .release import verify

    sock = socket.socket(fileno=int(sys.argv[2]))
    msg = receive(sock)
    folder = Path(msg.pop("folder"))
    plan, manifest = verify(folder, folder.name)
    if sys.argv[3] == "paper" and plan.simulation:
        from .paper import serve

        serve(
            sock,
            Path(msg["path"]),
            plan.scope.account,
            plan.simulation.cash,
            plan.simulation.fee,
            msg["create"],
            plan.simulation.inventory,
        )
    elif sys.argv[3] == "strategy":
        from .worker import serve as strategy

        strategy(sock, folder, plan, msg["state"])
    elif sys.argv[3] in {"history", "replay"}:
        from .history import recompute, run_history

        run = run_history if sys.argv[3] == "history" else recompute
        payload = to_json(run(folder, plan, Path(msg["source"])))
        for offset in range(0, len(payload), 65536):
            sock.sendall(payload[offset : offset + 65536])
        sock.close()
    else:
        raise ValueError("未知子进程")


def evaluate(folder, mode, source):
    """独立回算逐块返回。子进程失败时整份结果报错。"""
    proc, sock = run_child(folder, mode, source=str(source.resolve(strict=True)))
    try:
        sock.settimeout(None)
        data = bytearray()
        while part := sock.recv(65536):
            data.extend(part)
        if proc.wait() != 0:
            raise RuntimeError("冻结历史或逐笔复算进程失败")
        return from_json(data, allow_inf_nan=False)
    finally:
        close_child(proc, sock)


def close_child(proc, sock):
    """策略进程退出不影响账户。先通知正常关闭，再按上限强制回收。"""
    import subprocess

    sock.close()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    proc.scratch.cleanup()
