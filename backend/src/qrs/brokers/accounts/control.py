"""受管账户的本机控制口。只使用同一系统用户的私有套接字，快速客户端仅加载标准库。"""

import argparse
import json
import os
import socket
import socketserver
import struct
import threading
from pathlib import Path


def endpoint(key):
    """本机命名以环境和实际账户摘要为准，不随工作区或别名变化。"""
    import re

    if not re.fullmatch(r"(paper|live)-[a-f0-9]{20}", key):
        raise ValueError("账户定位无效")
    folder = Path(f"/tmp/qrs-{os.getuid()}")
    folder.mkdir(mode=0o700, exist_ok=True)
    if (
        folder.is_symlink()
        or folder.stat().st_uid != os.getuid()
        or folder.stat().st_mode & 0o077
    ):
        raise PermissionError("账户控制目录不可信")
    return str(folder / (key + ".sock"))


def peer(sock):
    """只认内核返回的对端身份，协议报文不能声明权限。"""
    _, uid, _ = struct.unpack(
        "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    if uid != os.getuid():
        raise PermissionError("账户入口拒绝跨用户访问")


def call(key, message, timeout=20):
    """一次一条消息。发送超时只能查询原指令，禁止换号重发。"""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(endpoint(key))
        peer(sock)
        sock.sendall(json.dumps(message).encode() + b"\n")
        with sock.makefile("rb") as stream:
            raw = stream.readline(1048576)
        if not raw.endswith(b"\n"):
            raise ConnectionError("发送端未确认，请核对原票和券商客户端")
        return json.loads(raw)


class Handler(socketserver.StreamRequestHandler):
    """停单绕过普通命令互斥区，查询不执行任何提交。"""

    def handle(self):
        """严格限定本机报文大小和可访问动作。"""
        from qrs.brokers.orders.manual import Command

        peer(self.request)
        self.request.settimeout(3)
        control = self.server.control
        account = control.account
        acknowledged = False
        attached = False

        def accepted(receipt):
            """先返回本机否决或持久受理，客户端掉线不影响后续处理。"""
            nonlocal acknowledged
            acknowledged = True
            try:
                self.wfile.write(
                    json.dumps(
                        dict(
                            ok=True,
                            result=receipt,
                            environment=account.manifest.environment,
                        )
                    ).encode()
                    + b"\n"
                )
            except OSError:
                return

        try:
            raw = self.rfile.readline(32769)
            if not raw.endswith(b"\n") or len(raw) > 32768:
                raise ValueError("请求过长或不完整")
            row = json.loads(raw)
            action = row["action"]
            if action == "attach":
                if self.server.attach is None:
                    raise PermissionError("本服务只接受账户操作，未启用自动策略接入")
                link = self.server.attach(control, row)
                with control.mutex:
                    if getattr(control, "closing", False):
                        link.close()
                        raise PermissionError("账户正在停止")
                    link.channel = self.request
                self.request.settimeout(None)
                attached = True
                link.serve(self.request, attached=True)
                return
            if action == "status":
                value = control.state()
            elif action == "receipt":
                value = control.receipt(row["id"])
            elif action == "inventory":
                with control.mutex:
                    value = account.reconcile()
            elif action == "order":
                with control.mutex:
                    value = control.status(row["client"]).model_dump(mode="json")
            elif action == "quote":
                with control.mutex:
                    if row["symbol"] not in account.manifest.symbols:
                        raise PermissionError("标的不在授权范围")
                    value = account.broker.latest_quote(row["symbol"]).model_dump(
                        mode="json"
                    )
            else:
                early = row.pop("acknowledge", False) is True
                value = control.execute(
                    Command.model_validate(row), accepted if early else None
                )
            answer = dict(ok=True, result=value)
        except Exception as error:
            if attached:
                # 协议已切换，策略通道自行关闭。清理原票失败要停单并保留复核责任。
                control.review(failure=error)
                return
            answer = dict(
                ok=False,
                error=type(error).__name__,
                reason=str(error)[:256]
                if type(error) in (ValueError, PermissionError)
                else "未确认，按原身份核对",
            )
        if acknowledged:
            return
        answer["environment"] = account.manifest.environment
        self.wfile.write(json.dumps(answer, ensure_ascii=False).encode() + b"\n")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """账户拥有者仅在持有发送锁时提供服务。"""

    attach = None
    request_queue_size = 128
    daemon_threads = False


def serve(path, claim=False, *, attach=None):
    """使用既有运行管理启动。断开时保留停单，不能在重启后自动授权。"""
    import signal

    from qrs.brokers.accounts.direct import AccountProfile, DirectAccount
    from qrs.brokers.orders.manual import ManualControl
    from qrs.config import get_settings

    profile = AccountProfile.read(path)
    if not profile.writable:
        raise PermissionError("只读档案不可启动写入进程")
    address = endpoint(profile.environment + "-" + profile.account_digest)
    account = DirectAccount(get_settings(), profile)
    end = threading.Event()

    def stop(*_):
        """信号先关写入，再收尾正在执行的动作。"""
        account.closing = True
        account.kill_switch.inhibit()
        end.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with account.connected(claim=claim):
        Path(address).unlink(missing_ok=True)
        with Server(address, Handler) as server:
            os.chmod(address, 0o600)
            server.control = ManualControl(account)
            server.attach = attach
            server.timeout = 0.2

            def review():
                """与人工停单独立的核对线程。无法核对时只阻断新增风险。"""
                while not end.wait(1):
                    server.control.review()

            worker = threading.Thread(target=review, name="account-reconciliation")
            worker.start()
            try:
                while not end.is_set() and account.clock.now() < profile.expires_at:
                    server.handle_request()
            finally:
                stop()
                worker.join()
                with server.control.mutex:
                    server.control.closing = True
                    link = getattr(server.control, "link", None)
                if link is not None and getattr(link, "channel", None):
                    try:
                        link.channel.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                Path(address).unlink(missing_ok=True)


def main():
    """人和代理使用同一个 JSON 指令协议。"""
    parser = argparse.ArgumentParser(
        description="本机账户控制，未确认的指令须按原身份查询"
    )
    commands = parser.add_subparsers(dest="mode", required=True)
    launch = commands.add_parser("serve")
    launch.add_argument("profile", type=Path)
    launch.add_argument("--claim", action="store_true")
    commands.add_parser("disarm").add_argument("profile", type=Path)
    send = commands.add_parser("send")
    send.add_argument("account")
    send.add_argument("message", help="指令 JSON，查询状态可直接写 status")
    args = parser.parse_args()
    if args.mode == "disarm":
        from qrs.brokers.accounts.direct import AccountProfile, DirectAccount
        from qrs.brokers.accounts.ownership import writer_lock
        from qrs.config import get_settings

        profile = AccountProfile.read(args.profile)
        if not profile.writable:
            raise PermissionError("只读账户不可停单")
        account = DirectAccount(get_settings(), profile)
        with writer_lock(account):
            account.kill_switch.halt(
                "account_service_disarm", operator=profile.operator, ensure_only=True
            )
        return
    if args.mode == "serve":
        serve(args.profile, args.claim)
        return
    try:
        reply = call(
            args.account,
            json.loads(args.message)
            if args.message.startswith("{")
            else {"action": args.message},
        )
    except OSError:
        parser.exit(2, "账户发送端未确认。请在已配置的券商原生客户端核验在途和持仓。\n")
    print(json.dumps(reply, ensure_ascii=False))
    if not reply["ok"]:
        parser.exit(1)


if __name__ == "__main__":
    main()
