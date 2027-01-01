"""核对专用 Paper 官方窗口并执行一次受约束的本机登录动作。

仅允许登记档案对应的本机资源；原始画面、识别文本与凭据不写日志。未知窗口、
竞争会话、二次认证、布局变化及重复尝试均返回需人工状态。此处不提交任何订单。
"""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values

from qrs.config import get_settings

from .connection_profiles import ConnectionProfiles, IbkrConnectionProfile
from .ibkr import IbkrConnectionConfig


@dataclass(frozen=True)
class GatewayLoginResult:
    """动作只表示本机提交情况，登录成功必须由独立只读探测确认。"""

    status: Literal["started", "submitted", "manual_required", "noop"]
    action: Literal[
        "none",
        "start_gateway",
        "submit_paper_login",
        "dismiss_expired_tokens",
        "accept_paper_disclaimer",
    ]
    reason: str


class _ActionFailure(RuntimeError):
    """携带可公开的固定失败原因，避免输出底层异常和秘密。"""


def _attempt_update(path: Path, state: str, *, step: str | None = None) -> None:
    """原子保存本次动作阶段，提交前先持久标记不确定边界。"""
    _private_file(path)
    record = json.loads(path.read_text())
    record["state"] = state
    record["updated_at"] = datetime.now(UTC).isoformat()
    if step is not None:
        record["step"] = step
    descriptor, name = tempfile.mkstemp(prefix=".login-stage-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(record, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _safe_failure_reason(message: str) -> str:
    """将内部核验失败映射成固定维护代码，不转发任意异常文本。"""
    return {
        "policy_changed": "policy_changed",
        "用户名字段核验未通过": "username_field_unverified",
        "密码字段填充核验未通过": "password_field_unverified",
        "提交按钮未明确标记 Paper": "paper_submit_button_unverified",
        "输入前官方窗口身份已变化": "window_identity_changed",
        "输入前无法确认 Paper 表单": "paper_login_not_confirmed",
        "输入焦点不属于已核验窗口及其内部字段": "window_focus_changed",
        "完整凭据无法通过当前键盘映射输入": "credential_keyboard_unsupported",
        "模态正文、按钮或布局尚未获明确核验": "modal_not_preapproved",
    }.get(message, "input_preflight_failed")


def _authorize_fd(descriptor: int) -> None:
    """通过匿名套接字向调用方重新核对最后时刻的自动操作权限。"""
    if descriptor < 0:
        return
    with socket.socket(fileno=os.dup(descriptor)) as channel:
        channel.settimeout(10)
        channel.sendall(b"?")
        if channel.recv(1) != b"1":
            raise RuntimeError("policy_changed")


def _invoke_child(
    profile: IbkrConnectionProfile,
    source: str,
    payload: dict[str, Any],
    *,
    timeout: int,
    still_authorized: Callable[[], bool] | None,
) -> subprocess.CompletedProcess[bytes]:
    """隔离图形环境，并在动作发生前经匿名管道执行调用方的即时权限回调。"""
    parent, child = socket.socketpair()

    def authorize() -> None:
        """回调异常按未授权处理，禁止把异常原文送进图形子进程。"""
        try:
            while parent.recv(1) == b"?":
                try:
                    allowed = still_authorized is None or bool(still_authorized())
                except Exception:
                    allowed = False
                parent.sendall(b"1" if allowed else b"0")
        except OSError:
            return

    worker = threading.Thread(target=authorize, daemon=True)
    worker.start()
    try:
        return subprocess.run(
            [
                sys.executable,
                "-c",
                source,
            ],
            input=json.dumps({**payload, "authorization_fd": child.fileno()}).encode(),
            env=_ui_environment(profile),
            capture_output=True,
            timeout=timeout,
            check=False,
            pass_fds=(child.fileno(),),
        )
    finally:
        child.close()
        parent.close()
        worker.join(timeout=1)


def _run_window_action(
    profile: IbkrConnectionProfile,
    source: str,
    payload: dict[str, Any],
    attempt: Path,
    *,
    timeout: int,
    uncertain_reason: str,
    still_authorized: Callable[[], bool] | None,
) -> None:
    """用已落盘的点击阶段区分预检超时和结果不明，保留人工核对限制。"""
    try:
        result = _invoke_child(
            profile,
            source,
            {**payload, "attempt": str(attempt)},
            timeout=timeout,
            still_authorized=still_authorized,
        )
    except subprocess.TimeoutExpired:
        if json.loads(attempt.read_text())["state"] == "preflight":
            _attempt_update(attempt, "preflight_timeout")
            raise _ActionFailure("input_preflight_timeout") from None
        raise _ActionFailure(uncertain_reason) from None
    if not result.returncode:
        return
    if json.loads(attempt.read_text())["state"] != "preflight":
        raise _ActionFailure(uncertain_reason)
    _attempt_update(attempt, "preflight_failed")
    try:
        reason = json.loads(result.stdout).get("reason", "input_preflight_failed")
    except (ValueError, AttributeError):
        reason = "input_preflight_failed"
    raise _ActionFailure(reason)


def _layout(profile: IbkrConnectionProfile) -> dict[str, str]:
    """读取明确登记的本机布局，公共代码不枚举账户、策略或私有目录。"""
    if ConnectionProfiles().get(profile.profile_id) != profile:
        raise ValueError("Gateway 档案与登记内容不同")
    path = get_settings().runtime_root / "ibkr/gateway-layouts.json"
    _private_file(path)
    value = json.loads(path.read_text()).get(profile.profile_id)
    if not isinstance(value, dict) or set(value) != {
        "gateway_id",
        "runtime_subdirectory",
        "account_file",
        "credential_prefix",
        "environment",
        "login_adapter",
    }:
        raise ValueError("Gateway 缺少完整且明确的本机布局")
    if (
        value["gateway_id"] != profile.gateway_id
        or value["environment"] != profile.environment.value
    ):
        raise ValueError("Gateway 布局与登记账户或环境不同")
    if Path(value["account_file"]).name != value["account_file"] or not re.fullmatch(
        r"[A-Z][A-Z0-9_]*_", value["credential_prefix"]
    ):
        raise ValueError("Gateway 凭据路由格式无效")
    return value


def _resources(profile: IbkrConnectionProfile) -> tuple[Path, Path]:
    """按已登记布局定位安装与运行目录，拒绝跨出安装目录的引用。"""
    layout = _layout(profile)
    installation = get_settings().runtime_root / "ibkr"
    runtime = (installation / layout["runtime_subdirectory"]).resolve()
    if not runtime.is_relative_to(installation.resolve()):
        raise ValueError("Gateway 运行目录越界")
    return installation, runtime


def _private_file(path: Path) -> None:
    """拒绝软链接、其他用户持有或可被其他用户读写的私有来源。"""
    if (
        not path.is_file()
        or path.is_symlink()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError("Gateway 私有来源缺失或权限不符")


def private_connection(profile: IbkrConnectionProfile) -> IbkrConnectionConfig:
    """读取既有私有账户路由并核对登记摘要，不修改进程环境。"""
    _, runtime = _resources(profile)
    account = os.environ.get(profile.account_env)
    if account is None:
        path = runtime / _layout(profile)["account_file"]
        _private_file(path)
        account = dotenv_values(path).get(profile.account_env)
    if (
        not account
        or not account.isalnum()
        or hashlib.sha256(account.encode()).hexdigest()[:20] != profile.account_digest
    ):
        raise ValueError("Gateway 私有账户路由与登记摘要不同")
    return IbkrConnectionConfig(
        environment=profile.environment,
        host=profile.host,
        port=profile.port,
        client_id=profile.client_id,
        account=account,
        profile_id=profile.profile_id,
        gateway_id=profile.gateway_id,
        market_subscription_limit=profile.market_subscription_limit,
        market_data_line_limit=profile.market_data_line_limit,
    )


def _ui_environment(profile: IbkrConnectionProfile) -> dict[str, str]:
    """为指定显示构造子进程环境，保持其他 Gateway 环境独立。"""
    installation, runtime = _resources(profile)
    authority = runtime / "Xauthority"
    _private_file(authority)
    libraries = [
        str(installation / "sysroot/usr/lib/x86_64-linux-gnu"),
        str(installation / "sysroot/lib/x86_64-linux-gnu"),
    ]
    return {
        **os.environ,
        "DISPLAY": f":{profile.display}",
        "XAUTHORITY": str(authority),
        "LD_LIBRARY_PATH": ":".join(libraries),
    }


def _xcommand(profile: IbkrConnectionProfile, name: str, *args: str) -> str:
    """执行只读 X11 查询，禁止把原始结果导出至日志。"""
    installation, _ = _resources(profile)
    result = subprocess.run(
        [str(installation / "sysroot/usr/bin" / name), *args],
        env=_ui_environment(profile),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("专用 X11 窗口查询失败")
    return result.stdout


def _official_window(profile: IbkrConnectionProfile) -> tuple[int, int, int, int, int]:
    """要求唯一官方 Java 窗口、正确显示和同用户进程，未知窗口直接拒绝。"""
    tree = _xcommand(profile, "xwininfo", "-root", "-tree")
    matches = []
    transients: dict[int, int] = {}
    candidates = [
        line
        for line in tree.splitlines()
        if re.search(r"(?:gateway|gwclient)", line, re.I)
    ]
    depth = min((len(line) - len(line.lstrip()) for line in candidates), default=0)
    for line in tree.splitlines():
        if len(line) - len(line.lstrip()) != depth:
            continue
        match = re.search(
            r'^\s*(0x[0-9a-fA-F]+)\s+"[^"]*".*?'
            r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)\s+\+(-?\d+)\+(-?\d+)",
            line,
            re.IGNORECASE,
        )
        if match is None:
            continue
        if int(match[2]) < 100 or int(match[3]) < 100:
            continue
        window = int(match[1], 16)
        details = _xcommand(profile, "xwininfo", "-id", str(window))
        if not re.search(r"Map State:\s*IsViewable\b", details):
            continue
        properties = _xcommand(
            profile,
            "xprop",
            "-id",
            str(window),
            "WM_CLASS",
            "_NET_WM_PID",
            "WM_TRANSIENT_FOR",
        )
        if not re.search(r"(?:ibgateway|gwclient)", properties, re.IGNORECASE):
            continue
        pid_match = re.search(r"_NET_WM_PID\(CARDINAL\)\s*=\s*(\d+)", properties)
        if pid_match is None:
            raise RuntimeError("官方窗口缺少可核验的进程身份")
        process = Path("/proc") / pid_match[1]
        environ = (process / "environ").read_bytes().split(b"\0")
        command = (process / "cmdline").read_bytes().lower()
        if (
            process.stat().st_uid != os.getuid()
            or f"DISPLAY=:{profile.display}".encode() not in environ
            or not any(value in command for value in (b"ibgateway", b"gwclient"))
        ):
            raise RuntimeError("官方窗口进程与专用显示不符")
        matches.append(
            (window, int(match[6]), int(match[7]), int(match[2]), int(match[3]))
        )
        transient = re.search(r"WM_TRANSIENT_FOR.*?(0x[0-9a-fA-F]+)", properties)
        if transient:
            transients[window] = int(transient[1], 16)
    if len(matches) == 2:
        identifiers = {item[0] for item in matches}
        dialogs = [item for item in matches if transients.get(item[0]) in identifiers]
        if len(dialogs) == 1:
            return dialogs[0]
    if len(matches) != 1:
        raise RuntimeError("专用官方 Gateway 窗口无法唯一核对")
    return matches[0]


def _ocr(
    image: Any, profile: IbkrConnectionProfile, *, line: bool = False, tsv: bool = False
) -> str:
    """通过 stdin 识别内存画面，不生成截图或识别结果文件。"""
    installation, _ = _resources(profile)
    local = installation / "tools/ocr/sysroot"
    binary = local / "usr/bin/tesseract"
    env = _ui_environment(profile)
    options: list[str] = []
    if binary.is_file():
        models = list(local.glob("usr/share/tesseract-ocr/*/tessdata/eng.traineddata"))
        if len(models) != 1:
            raise RuntimeError("持久 OCR 英文模型缺失或不唯一")
        options = ["--tessdata-dir", str(models[0].parent)]
        env["LD_LIBRARY_PATH"] = (
            str(local / "usr/lib/x86_64-linux-gnu") + ":" + env["LD_LIBRARY_PATH"]
        )
    else:
        system = shutil.which("tesseract")
        if system is None:
            raise RuntimeError("缺少持久 OCR 工具")
        binary = Path(system)
    buffer = BytesIO()
    if line:
        from PIL import ImageOps, ImageStat

        image = image.convert("L")
        if ImageStat.Stat(image).mean[0] < 127:
            image = ImageOps.invert(image)
        image = ImageOps.expand(image, border=10, fill=255)
    image.resize((image.width * 3, image.height * 3)).save(buffer, format="PNG")
    result = subprocess.run(
        [
            str(binary),
            "stdin",
            "stdout",
            *options,
            "--psm",
            "7" if line else "6",
            *(["tsv"] if tsv else []),
        ],
        input=buffer.getvalue(),
        env=env,
        capture_output=True,
        timeout=8,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("官方窗口识别失败")
    return result.stdout.decode(errors="replace").strip()


def _classify_text(text: str) -> dict[str, Any]:
    """只导出状态，保留 IB Server 行与其明确状态之间的对应关系。"""
    normalized = re.sub(r"\s+", " ", text).casefold()
    if any(
        value in normalized
        for value in (
            "competing",
            "another session",
            "logged in from another",
            "session conflict",
        )
    ):
        return {"state": "competing", "upstream_connected": False}
    if any(
        value in normalized
        for value in (
            "two-factor",
            "two factor",
            "security code",
            "verification code",
            "ib key",
            "authentication request",
            "challenge code",
            "check your phone",
        )
    ):
        return {"state": "two_factor", "upstream_connected": False}
    token_notice = (
        "connection to server failed the security tokens associated with your login "
        "credentials have expired routinely in accordance with our security protocols "
        "please manually enter your username and password to access ib gateway"
    )
    words = " ".join(re.findall(r"[a-z0-9]+", normalized))
    if token_notice in words:
        return {"state": "token_expired", "upstream_connected": False}
    if "simulated trading" in normalized and "please confirm" in normalized:
        return {"state": "paper_warning", "upstream_connected": False}
    if (
        re.search(r"paper\s+log\s*in", normalized)
        and "paper trading" in normalized
        and (
            ("password" in normalized and re.search(r"user\s*name", normalized))
            or ("ib api" in normalized and "ib gateway" in normalized)
        )
    ):
        return {"state": "login", "upstream_connected": False}
    for line in text.splitlines():
        if re.search(
            r"\b(?:IB\s+Server|Interactive\s+Brokers\s+API\s+Server)\b",
            line,
            re.IGNORECASE,
        ):
            if re.search(
                r"\b(disconnected|not connected|connecting|inactive)\b", line, re.I
            ):
                return {"state": "disconnected", "upstream_connected": False}
            if re.search(r"\bconnected\b", line, re.IGNORECASE):
                return {"state": "connected", "upstream_connected": True}
    return {"state": "unknown", "upstream_connected": None}


def _capture(profile: IbkrConnectionProfile, box: tuple[int, ...]) -> Any:
    """用显式显示和认证文件获取内存画面，保持全局环境不变。"""
    from PIL import Image

    # ImageGrab 依赖进程全局 XAUTHORITY；独立子进程避免污染另一个实例。
    source = (
        "from PIL import ImageGrab; import sys; "
        "im=ImageGrab.grab(xdisplay=sys.argv[1]); "
        "im.crop(tuple(map(int,sys.argv[2:]))).save(sys.stdout.buffer,format='PNG')"
    )
    result = subprocess.run(
        [sys.executable, "-c", source, f":{profile.display}", *map(str, box)],
        capture_output=True,
        env=_ui_environment(profile),
        timeout=5,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("专用官方窗口无法读取")
    return Image.open(BytesIO(result.stdout)).copy()


def inspect_gateway_window(profile: IbkrConnectionProfile) -> dict[str, Any]:
    """只读检查官方窗口；缺少显示、工具或识别证据时明确返回 unknown。"""
    _resources(profile)
    try:
        _, x, y, width, height = _official_window(profile)
        image = _capture(profile, (x, y, x + width, y + height))
        observed = _classify_text(_ocr(image, profile))
        if observed["state"] == "unknown" and image.size == (790, 610):
            button = _ocr(image.crop((330, 378, 500, 405)), profile, line=True)
            mode = _ocr(image.crop((445, 212, 595, 236)), profile, line=True)
            if re.fullmatch(r"paper\s*log\s*in", button.strip(), re.I) and re.fullmatch(
                r"[_|]?\s*paper\s+trading", mode.strip(), re.I
            ):
                return {"state": "login", "upstream_connected": False}
        return observed
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return {"state": "unavailable", "upstream_connected": None}


def _credentials(profile: IbkrConnectionProfile) -> tuple[str, str]:
    """从用户明确维护的 工作区 .env 读取对应账户字段，并先核对账户路由。"""
    private_connection(profile)
    from qrs.config import get_settings

    path = get_settings().env_path
    _private_file(path)
    prefix = _layout(profile)["credential_prefix"]
    values = dotenv_values(path)
    username, password = (
        values.get(prefix + "USERNAME"),
        values.get(prefix + "PASSWORD"),
    )
    if not username or not password:
        raise ValueError("credential_fields_missing")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{3,}", username):
        raise ValueError("credential_username_invalid")
    if any(
        ord(char) < 33 or ord(char) > 126
        for value in (username, password)
        for char in value
    ):
        raise ValueError("credential_keyboard_unsupported")
    return username, password


def _start_gateway(
    profile: IbkrConnectionProfile, still_authorized: Callable[[], bool] | None = None
) -> GatewayLoginResult:
    """仅在指定端口、显示与监督锁全部空闲时调用已有启动器，不停止任何进程。"""
    installation, runtime = _resources(profile)
    # 只允许从当前源码安装寻找运维工具。用户工作区及其运行目录只保存数据。
    root = get_settings().backend_root.parent
    launcher = root / "scripts/operations/start-ibkr-gateway.sh"
    if not launcher.is_file() or not (launcher.parent / "ibkr-profile.sh").is_file():
        return GatewayLoginResult(
            "manual_required", "none", "gateway_launcher_unavailable"
        )
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (runtime / "gateway.lock").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return GatewayLoginResult("noop", "none", "gateway_supervisor_running")
        if Path(f"/tmp/.X11-unix/X{profile.display}").exists():
            return GatewayLoginResult(
                "manual_required", "none", "display_already_owned"
            )
        try:
            with socket.socket(
                socket.AF_INET6 if profile.host == "::1" else socket.AF_INET
            ) as sock:
                sock.bind((profile.host, profile.port))
        except OSError:
            return GatewayLoginResult(
                "manual_required", "none", "api_port_already_owned"
            )
        # 已有启动器将自行再次获取同一锁；先释放，启动竞争由该锁阻止。
        fcntl.flock(lease, fcntl.LOCK_UN)
        logs = runtime / "logs"
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(
            logs / "session-start.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        with os.fdopen(descriptor, "ab") as output:
            if still_authorized is not None and not still_authorized():
                return GatewayLoginResult("noop", "none", "policy_changed")
            subprocess.Popen(
                [
                    "bash",
                    str(launcher),
                    "--profile",
                    profile.profile_id,
                ],
                cwd=root,
                env={**os.environ, "QRS_RUNTIME_ROOT": str(installation.parent)},
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )
    return GatewayLoginResult(
        "started", "start_gateway", "awaiting_official_login_window"
    )


def _send_login(
    profile: IbkrConnectionProfile,
    window: tuple[int, int, int, int, int],
    username: str,
    password: str,
    attempt: Path,
    still_authorized: Callable[[], bool] | None = None,
) -> None:
    """在隔离环境的短生命周期子进程输入凭据，秘密只经匿名管道传递。"""
    source = """
import json
import sys
from pathlib import Path
from qrs.brokers.adapters.ibkr.gateway_login import (
    _input_local, _safe_failure_reason,
)
from qrs.brokers.adapters.ibkr.connection_profiles import IbkrConnectionProfile
v = json.load(sys.stdin)
try:
    _input_local(IbkrConnectionProfile.model_validate(v['profile']),
                 tuple(v['window']), v['username'], v['password'], Path(v['attempt']),
                 v['authorization_fd'])
except Exception as error:
    print(json.dumps({'reason': _safe_failure_reason(str(error))}))
    raise SystemExit(2)
"""
    _run_window_action(
        profile,
        source,
        {
            "profile": profile.model_dump(mode="json"),
            "window": window,
            "username": username,
            "password": password,
        },
        attempt,
        timeout=45,
        uncertain_reason="login_submission_uncertain",
        still_authorized=still_authorized,
    )


def _input_local(
    profile: IbkrConnectionProfile,
    window: tuple[int, int, int, int, int],
    username: str,
    password: str,
    attempt: Path,
    authorization_fd: int = -1,
) -> None:
    """核对窗口、焦点和 Paper 按钮后完整输入；账户身份由券商实际回报确认。

    图像识别不能可靠区分用户名的形似字符，官方字段也不提供文本复制。
    输入前核验全部字符的键盘映射，提交只记录动作，真实探针再核验账户摘要。
    """
    if _official_window(profile) != window:
        raise RuntimeError("输入前官方窗口身份已变化")
    identifier, x, y, width, height = window
    if inspect_gateway_window(profile)["state"] != "login":
        raise RuntimeError("输入前无法确认 Paper 表单")
    _attempt_update(attempt, "preflight", step="official_paper_form_verified")
    x11 = ctypes.CDLL("libX11.so.6")
    xtst = ctypes.CDLL("libXtst.so.6")
    pointer, ulong, integer = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int
    signatures = {
        "XOpenDisplay": ([ctypes.c_char_p], pointer),
        "XCloseDisplay": ([pointer], integer),
        "XRaiseWindow": ([pointer, ulong], integer),
        "XSetInputFocus": ([pointer, ulong, integer, ulong], integer),
        "XGetInputFocus": (
            [pointer, ctypes.POINTER(ulong), ctypes.POINTER(integer)],
            integer,
        ),
        "XQueryTree": (
            [
                pointer,
                ulong,
                ctypes.POINTER(ulong),
                ctypes.POINTER(ulong),
                ctypes.POINTER(ctypes.POINTER(ulong)),
                ctypes.POINTER(ctypes.c_uint),
            ],
            integer,
        ),
        "XFree": ([pointer], integer),
        "XFlush": ([pointer], integer),
        "XKeysymToKeycode": ([pointer, ulong], ctypes.c_ubyte),
        "XkbKeycodeToKeysym": ([pointer, ctypes.c_ubyte, integer, integer], ulong),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(x11, name)
        function.argtypes, function.restype = arguments, result
    xtst.XTestFakeKeyEvent.argtypes = [pointer, ctypes.c_uint, integer, ulong]
    xtst.XTestFakeButtonEvent.argtypes = [pointer, ctypes.c_uint, integer, ulong]
    xtst.XTestFakeMotionEvent.argtypes = [pointer, integer, integer, integer, ulong]
    display = x11.XOpenDisplay(f":{profile.display}".encode())
    if not display:
        raise RuntimeError("专用 X11 认证未通过")

    def focused() -> None:
        """每次输入前要求焦点仍指向已核验的官方窗口。"""
        focus, revert = ulong(), integer()
        x11.XGetInputFocus(display, ctypes.byref(focus), ctypes.byref(revert))
        current = focus.value
        for _ in range(12):
            if current == identifier:
                return
            root, parent = ulong(), ulong()
            children, count = ctypes.POINTER(ulong)(), ctypes.c_uint()
            queried = x11.XQueryTree(
                display,
                current,
                ctypes.byref(root),
                ctypes.byref(parent),
                ctypes.byref(children),
                ctypes.byref(count),
            )
            if children:
                x11.XFree(children)
            if not queried or not parent.value or parent.value == current:
                break
            current = parent.value
        raise RuntimeError("输入焦点不属于已核验窗口及其内部字段")

    def key(symbol: int, down: bool) -> None:
        """发送已预检的键盘符号；不记录符号或秘密文本。"""
        code = x11.XKeysymToKeycode(display, symbol)
        if not code:
            raise RuntimeError("键盘映射无法表示凭据字符")
        xtst.XTestFakeKeyEvent(display, code, int(down), 0)

    def click(relative_x: int, relative_y: int, *, submit: bool = False) -> None:
        """点击前重新确认窗口未移动、未被替换。"""
        if _official_window(profile) != window:
            raise RuntimeError("点击前窗口布局或身份已变化")
        focused()
        if submit:
            _authorize_fd(authorization_fd)
            _attempt_update(attempt, "submission_uncertain")
        xtst.XTestFakeMotionEvent(display, -1, x + relative_x, y + relative_y, 0)
        xtst.XTestFakeButtonEvent(display, 1, 1, 0)
        xtst.XTestFakeButtonEvent(display, 1, 0, 0)
        x11.XFlush(display)
        time.sleep(0.15)
        if not submit:
            focused()

    def enter(value: str) -> None:
        """清空当前字段，再按已核验的键盘层输入完整字段。"""
        key(0xFFE3, True)
        key(ord("a"), True)
        key(ord("a"), False)
        key(0xFFE3, False)
        for char in value:
            focused()
            code = x11.XKeysymToKeycode(display, ord(char))
            shifted = x11.XkbKeycodeToKeysym(display, code, 0, 0) != ord(char)
            if shifted:
                key(0xFFE1, True)
            key(ord(char), True)
            key(ord(char), False)
            if shifted:
                key(0xFFE1, False)
            x11.XFlush(display)
            time.sleep(0.03)

    try:
        # 在键入任何秘密前预检全部字符，防止部分输入后才发现键盘不支持。
        for char in username + password:
            code = x11.XKeysymToKeycode(display, ord(char))
            if not code or ord(char) not in {
                x11.XkbKeycodeToKeysym(display, code, 0, level) for level in (0, 1)
            }:
                raise RuntimeError("完整凭据无法通过当前键盘映射输入")
        _attempt_update(attempt, "preflight", step="keyboard_verified")
        x11.XRaiseWindow(display, identifier)
        x11.XSetInputFocus(display, identifier, 2, 0)
        x11.XFlush(display)
        time.sleep(0.2)
        focused()
        click(375, 282)
        enter(username)
        _attempt_update(attempt, "preflight", step="username_entered")
        click(375, 320)
        enter(password)
        _attempt_update(attempt, "preflight", step="password_entered")
        image = _capture(profile, (x, y, x + width, y + height))
        actual_password = _ocr(image.crop((245, 309, 590, 330)), profile, line=True)
        button = _ocr(image.crop((330, 378, 500, 405)), profile, line=True)
        if "password" in actual_password.casefold() or not actual_password.strip():
            raise RuntimeError("密码字段填充核验未通过")
        if not re.search(r"paper\s+log\s*in", button, re.IGNORECASE):
            raise RuntimeError("提交按钮未明确标记 Paper")
        _attempt_update(attempt, "preflight", step="filled_form_verified")
        click(415, 391, submit=True)
        _attempt_update(attempt, "submitted")
    finally:
        for symbol in (0xFFE1, 0xFFE3):
            key(symbol, False)
        x11.XFlush(display)
        x11.XCloseDisplay(display)


def _modal_point(
    image: Any, profile: IbkrConnectionProfile, kind: str
) -> tuple[int, int]:
    """只认可已人工查看的固定模态全文、尺寸及按钮，附加条款直接拒绝。"""
    if kind == "token_expired" and image.size in {(719, 146), (719, 147)}:
        expected = (
            "connection to server failed the security tokens associated with your "
            "login credentials have expired routinely in accordance with our "
            "security protocols "
            "please manually enter your username and password to access ib gateway"
        )
        body = _ocr(image.crop((74, 27, 710, 80)), profile)
        button = _ocr(image.crop((343, 105, 377, 125)), profile, line=True)
        normalized = " ".join(re.findall(r"[a-z0-9]+", body.casefold()))
        if normalized == expected and button.strip().casefold() == "ok":
            return (359, 115)
    if kind == "paper_warning" and image.size == (501, 260):
        expected = (
            "this is not a brokerage account this is a paper trading account in "
            "which you can engage in simulated trading please confirm that you "
            "understand and wish to conduct simulated trading before proceeding"
        )
        body = _ocr(image.crop((125, 68, 460, 175)), profile)
        button = _ocr(image.crop((170, 230, 329, 250)), profile, line=True)
        extra = _ocr(image.crop((125, 176, 475, 213)), profile)
        normalized = " ".join(re.findall(r"[a-z0-9]+", body.casefold()))
        if normalized == expected and re.fullmatch(
            r"[il|] understand and accept", button.strip(), re.I
        ):
            if not re.search(r"[A-Za-z0-9]", extra):
                return (250, 240)
    raise RuntimeError("模态正文、按钮或布局尚未获明确核验")


def _confirm_modal(
    profile: IbkrConnectionProfile,
    window: tuple[int, int, int, int, int],
    kind: str,
    attempt: Path,
    still_authorized: Callable[[], bool] | None = None,
) -> None:
    """用隔离环境执行有限模态动作，子进程再次核对全部证据。"""
    source = """
import json
import sys
from pathlib import Path
from qrs.brokers.adapters.ibkr.connection_profiles import IbkrConnectionProfile
from qrs.brokers.adapters.ibkr.gateway_login import (
    _confirm_local, _safe_failure_reason,
)
value = json.load(sys.stdin)
try:
    _confirm_local(IbkrConnectionProfile.model_validate(value['profile']),
                   tuple(value['window']), value['kind'], Path(value['attempt']),
                   value['authorization_fd'])
except Exception as error:
    print(json.dumps({'reason': _safe_failure_reason(str(error))}))
    raise SystemExit(2)
"""
    _run_window_action(
        profile,
        source,
        {
            "profile": profile.model_dump(mode="json"),
            "window": window,
            "kind": kind,
        },
        attempt,
        timeout=30,
        uncertain_reason="modal_submission_uncertain",
        still_authorized=still_authorized,
    )


def _confirm_local(
    profile: IbkrConnectionProfile,
    window: tuple[int, int, int, int, int],
    kind: str,
    attempt: Path,
    authorization_fd: int = -1,
) -> None:
    """仅点击已核验官方模态中的唯一指定按钮，不模拟任何键盘输入。"""
    if _official_window(profile) != window:
        raise RuntimeError("模态窗口身份已变化")
    identifier, x, y, width, height = window
    image = _capture(profile, (x, y, x + width, y + height))
    if _classify_text(_ocr(image, profile))["state"] != kind:
        raise RuntimeError("模态状态已变化")
    relative_x, relative_y = _modal_point(image, profile, kind)
    x11, xtst = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
    pointer, ulong, integer = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int
    x11.XOpenDisplay.argtypes, x11.XOpenDisplay.restype = [ctypes.c_char_p], pointer
    x11.XCloseDisplay.argtypes = [pointer]
    x11.XRaiseWindow.argtypes = [pointer, ulong]
    x11.XSetInputFocus.argtypes = [pointer, ulong, integer, ulong]
    x11.XGetInputFocus.argtypes = [
        pointer,
        ctypes.POINTER(ulong),
        ctypes.POINTER(integer),
    ]
    x11.XFlush.argtypes = [pointer]
    xtst.XTestFakeMotionEvent.argtypes = [pointer, integer, integer, integer, ulong]
    xtst.XTestFakeButtonEvent.argtypes = [pointer, ctypes.c_uint, integer, ulong]
    display = x11.XOpenDisplay(f":{profile.display}".encode())
    if not display:
        raise RuntimeError("无法认证专用模态显示")
    try:
        x11.XRaiseWindow(display, identifier)
        x11.XSetInputFocus(display, identifier, 2, 0)
        x11.XFlush(display)
        focus, revert = ulong(), integer()
        x11.XGetInputFocus(display, ctypes.byref(focus), ctypes.byref(revert))
        if focus.value != identifier or _official_window(profile) != window:
            raise RuntimeError("模态焦点或身份已变化")
        _authorize_fd(authorization_fd)
        _attempt_update(attempt, "submission_uncertain")
        xtst.XTestFakeMotionEvent(display, -1, x + relative_x, y + relative_y, 0)
        xtst.XTestFakeButtonEvent(display, 1, 1, 0)
        xtst.XTestFakeButtonEvent(display, 1, 0, 0)
        x11.XFlush(display)
        _attempt_update(attempt, "submitted")
    finally:
        x11.XCloseDisplay(display)


def login_paper_gateway(
    profile: IbkrConnectionProfile,
    *,
    incident_id: str,
    still_authorized: Callable[[], bool] | None = None,
) -> GatewayLoginResult:
    """为已登记的独立 Paper 窗口执行一次登录；竞争和二次认证交由人工处理。

    每个已登记事故的每种动作最多提交一次，失败不自动清除标记。调用方只可在
    独立证实恢复后的新故障分配新事故标识。提交后仍须探测真实账户和上游。
    """
    if _layout(profile)["login_adapter"] != "ibkr_official_paper":
        raise ValueError("尚未实现该明确配置的官方登录界面适配")
    _resources(profile)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", incident_id):
        raise ValueError("Gateway 登录事故标识格式无效")
    if profile.login_mode != "independent":
        return GatewayLoginResult(
            "manual_required", "none", "automatic_login_not_authorized"
        )
    private_connection(profile)
    _, runtime = _resources(profile)
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (runtime / "session-login.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return GatewayLoginResult("noop", "none", "login_action_in_progress")
        if not Path(f"/tmp/.X11-unix/X{profile.display}").exists():
            try:
                _official_window(profile)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                return _start_gateway(profile, still_authorized)
        observed = inspect_gateway_window(profile)
        if observed["state"] == "connected":
            return GatewayLoginResult("noop", "none", "gateway_window_connected")
        actionable = {"login", "token_expired", "paper_warning"}
        if observed["state"] not in actionable:
            return GatewayLoginResult(
                "manual_required", "none", "gateway_" + observed["state"]
            )
        state = runtime / "supervisor.state"
        try:
            _private_file(state)
            pid, generation = state.read_text().split()[:2]
            process = Path("/proc") / str(int(pid))
            actual = (process / "stat").read_text().rsplit(")", 1)[1].split()[19]
            if generation != actual or not (process / "fd/9").samefile(
                runtime / "gateway.lock"
            ):
                raise ValueError("监督进程身份已变化")
            token = hashlib.sha256(
                (incident_id + ":" + observed["state"]).encode()
            ).hexdigest()[:20]
            prefix = f"session-login-attempt-{token}"
            previous = sorted(runtime.glob(prefix + "*.json"))
            for old in previous:
                _private_file(old)
                if json.loads(old.read_text()).get("state") != "preflight_failed":
                    return GatewayLoginResult(
                        "manual_required", "none", "login_already_attempted"
                    )
            if len(previous) >= 3:
                return GatewayLoginResult(
                    "manual_required", "none", "preflight_retry_limit"
                )
            suffix = "" if not previous else f"-preflight-{len(previous) + 1}"
            attempt = runtime / (prefix + suffix + ".json")
            window = _official_window(profile)
            if observed["state"] == "login" and window[3:] != (790, 610):
                return GatewayLoginResult(
                    "manual_required", "none", "unknown_login_layout"
                )
            user, secret = _credentials(profile)
            try:
                descriptor = os.open(
                    attempt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                with os.fdopen(descriptor, "w") as output:
                    json.dump(
                        {
                            "state": "preflight",
                            "profile_id": profile.profile_id,
                            "incident_id": incident_id,
                            "kind": observed["state"],
                        },
                        output,
                    )
                    output.flush()
                    os.fsync(output.fileno())
                if observed["state"] == "login":
                    _send_login(
                        profile, window, user, secret, attempt, still_authorized
                    )
                else:
                    _confirm_modal(
                        profile, window, observed["state"], attempt, still_authorized
                    )
            finally:
                user = secret = ""
        except _ActionFailure as error:
            if str(error) == "policy_changed":
                return GatewayLoginResult("noop", "none", "policy_changed")
            return GatewayLoginResult("manual_required", "none", str(error))
        except ValueError as error:
            reason = (
                str(error)
                if str(error).startswith("credential_")
                else "preflight_configuration_invalid"
            )
            return GatewayLoginResult("manual_required", "none", reason)
        except (
            OSError,
            RuntimeError,
            KeyError,
            TypeError,
            subprocess.TimeoutExpired,
        ):
            return GatewayLoginResult(
                "manual_required", "none", "login_safety_check_failed"
            )
        if observed["state"] == "token_expired":
            return GatewayLoginResult(
                "submitted", "dismiss_expired_tokens", "awaiting_paper_login_window"
            )
        if observed["state"] == "paper_warning":
            return GatewayLoginResult(
                "submitted",
                "accept_paper_disclaimer",
                "awaiting_independent_api_verification",
            )
        return GatewayLoginResult(
            "submitted", "submit_paper_login", "awaiting_independent_api_verification"
        )


def login_gateway(
    profile: IbkrConnectionProfile,
    *,
    incident_id: str,
    still_authorized: Callable[[], bool] | None = None,
) -> GatewayLoginResult:
    """按已配置界面适配执行登录，权限由部署策略及提交前复核决定。"""
    return login_paper_gateway(
        profile, incident_id=incident_id, still_authorized=still_authorized
    )
