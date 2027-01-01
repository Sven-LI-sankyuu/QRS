"""持续执行命令行。登记、冻结、接管、策略许可和人工指令分别生效。"""

import getpass
import json
import os
import socket
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal

import typer

from qrs.io import sha256_file

from .channel import evaluate, receive, send
from .journal import as_bytes
from .market import MAX_WATCH_SECONDS, availability
from .query import read
from .release import Deployment, freeze, identity, register, resolve, verify

app = typer.Typer(
    help="独立账户执行。外部入口只限已验证的模拟账户。",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)


def show(value):
    """只输出结构化回执。"""
    typer.echo(as_bytes(value).decode())


def _config(path, sandbox, external):
    """从冻结前后共用的解析器核对实际写入范围。"""
    plan = Deployment.model_validate_json(path.read_bytes())
    return plan, resolve(plan, sandbox, external)


@app.command("inspect")
def inspect_plan(
    config: Path, sandbox: Path | None = None, external: str | None = None
):
    """首次操作前只读解析工作区、锁、配额、账本与通知。"""
    plan, r = _config(config, sandbox, external)
    show(
        dict(
            resources=r.evidence(),
            previous=sha256_file(r.owner) if r.owner.exists() else None,
            **(dict(market=availability(r, plan.gateway)) if plan.gateway else {}),
        )
    )


@app.command("register")
def register_plan(
    config: Path, sandbox: Path | None = None, external: str | None = None
):
    """按工作区声明登记规则及输入适配。"""
    show(register(*_config(config, sandbox, external)))


@app.command("freeze")
def freeze_plan(config: Path, sandbox: Path | None = None, external: str | None = None):
    """冻结已登记源码、资源与授权上界。"""
    show(freeze(*_config(config, sandbox, external)))


def _chosen(
    folder, sha256, sandbox, external, *, account_only=False, observe_only=False
):
    """按清单与实际路径定位。只读和在场处置独立于策略文件，新增风险须完整复核。"""
    folder = folder.resolve(strict=True)
    plan, meta = (identity if account_only else verify)(folder, sha256)
    r = resolve(plan, sandbox, external, account_only=account_only)
    # 查历史只依赖冻结账户的原账。控制、发送和写入发件箱仍要求当前发布。
    matches = (
        meta["resources"]["ledger"] == str(r.ledger)
        if account_only and observe_only
        else meta["resources"] == r.evidence()
    )
    if folder != r.root / "releases" / sha256 or not matches:
        raise ValueError("控制端实际路径与授权不同")
    return r


@app.command()
def history(
    folder: Path, sha256: str, events: Path, sandbox: Annotated[Path, typer.Option()]
):
    """用冻结规则与历史组合引擎独立撮合逐行 JSON 行情。"""
    _chosen(folder, sha256, sandbox, None)
    show(evaluate(folder.resolve(), "history", events))


@app.command()
def replay(
    folder: Path, sha256: str, sandbox: Path | None = None, external: str | None = None
):
    """用双端原生模板复算既有账本的每次回调、检查点和下一动作。"""
    r = _chosen(folder, sha256, sandbox, external)
    show(evaluate(folder.resolve(), "replay", r.ledger))


@app.command()
def check(
    folder: Path,
    sha256: str,
    external: str = typer.Option(...),
    offline: bool = False,
    seconds: Annotated[int | None, typer.Option(min=1, max=MAX_WATCH_SECONDS)] = None,
):
    """只读核验。--offline 核对配置，--seconds 连续记录盈透估值与行情。"""
    if seconds is not None and offline:
        raise typer.BadParameter("离线核验不能要求连续回读")
    _frozen(
        folder,
        sha256,
        "validate" if offline else "check",
        None,
        external,
        None,
        seconds,
    )


@app.command()
def watch(
    folder: Path,
    sha256: str,
    seconds: int = typer.Argument(..., min=1, max=MAX_WATCH_SECONDS),
    external: str = typer.Option(...),
):
    """只读观察独立盈透网关行情，不取得账户发送权。每行输出一个原始事件或覆盖统计。"""
    _frozen(folder, sha256, "watch", None, external, None, seconds=seconds)


@app.command()
def start(
    folder: Path,
    sha256: str,
    action: Literal["claim", "resume", "upgrade", "restore"],
    sandbox: Path | None = None,
    external: str | None = None,
    previous: str | None = None,
):
    """首次接管、原版重连、停单后换版或丢库后显式接管。"""
    _frozen(folder, sha256, action, sandbox, external, previous)


def _frozen(folder, sha256, action, sandbox, external, previous, seconds=None):
    """每次核验或接管都由同一冻结解释器入口加载。"""
    r = _chosen(folder, sha256, sandbox, external)
    folder = folder.resolve()
    params = dict(
        folder=str(folder),
        digest=sha256,
        sandbox=str(sandbox.resolve()) if sandbox else None,
        external=external,
        action=action,
        previous=previous,
        operator=getpass.getuser(),
    )
    if seconds is not None:
        params["seconds"] = seconds
    env = {**os.environ, "QRS_WORKSPACE": str(r.settings.workspace_root)}
    program = """import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from qrs.execution.service import run
args=json.loads(sys.argv[2])
for key in ("folder","sandbox"):
    if args[key]:
        args[key]=Path(args[key])
run(**args)
"""
    os.execve(
        sys.executable,
        [
            sys.executable,
            "-IB",
            "-c",
            program,
            str(folder / "platform"),
            json.dumps(params),
        ],
        env,
    )


def request(resources, release, op, **args):
    """独立本机控制。回执丢失先核对原身份，调用端不自动重试。"""
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(30)
        conn.connect(resources.socket)
        send(conn, dict(op=op, release=release, args=args))
        result = receive(conn)
    if not result["ok"]:
        raise typer.BadParameter(result["reason"])
    return result["result"]


@app.command()
def audit(
    folder: Path,
    sha256: str,
    sandbox: Path | None = None,
    external: str | None = None,
    details: bool = False,
):
    """只读复核本账户的原票、逐笔、消费进度与保护缺口，按发布和动作来源分别计时。"""
    from .audit import review

    r = _chosen(folder, sha256, sandbox, external, account_only=True, observe_only=True)
    show(review(r.ledger, details=details))


@app.command()
def observe(
    folder: Path,
    sha256: str,
    sandbox: Path | None = None,
    external: str | None = None,
    seconds: Annotated[int, typer.Option(min=0)] = 0,
    outbox: bool = False,
):
    """只读跟踪成交、费用、告警及恢复。默认只打印，显式 --outbox 才提交统一发件箱。"""
    from qrs.notifications.execution import observe as follow

    r = _chosen(
        folder,
        sha256,
        sandbox,
        external,
        account_only=not outbox,
        observe_only=not outbox,
    )
    end = time.monotonic() + seconds
    with closing(follow(r, sha256, outbox=outbox)) as stream:
        for row in stream:
            show(row)
            if (remaining := end - time.monotonic()) <= 0:
                break
            time.sleep(min(1, remaining))


@app.command()
def status(
    folder: Path,
    sha256: str,
    sandbox: Path | None = None,
    external: str | None = None,
    offline: bool = False,
):
    """在线查询实际进程和账户，离线只读已提交的事实。"""
    r = _chosen(
        folder, sha256, sandbox, external, account_only=True, observe_only=offline
    )
    show(read(r.ledger) if offline else request(r, sha256, "status"))


@app.command()
def control(
    folder: Path,
    sha256: str,
    expected: int,
    reason: str,
    mode: Literal["ACTIVE", "REDUCE_ONLY", "HALTED"] | None = None,
    paused: bool | None = None,
    all_stopped: bool | None = None,
    sandbox: Path | None = None,
    external: str | None = None,
):
    """按当前修订更新权限、暂停或全部禁写。解除限制需要新的显式命令。"""
    if mode is None and paused is None and all_stopped is None:
        raise typer.BadParameter("控制动作为空")
    restrict = (
        mode in {None, "HALTED"} and paused is not False and all_stopped is not False
    )
    r = _chosen(folder, sha256, sandbox, external, account_only=restrict)
    show(
        request(
            r,
            sha256,
            "control",
            expected=expected,
            reason=reason,
            operator=getpass.getuser(),
            mode=mode,
            paused=paused,
            all_stopped=all_stopped,
        )
    )


@app.command()
def manual(
    folder: Path,
    sha256: str,
    expected: int,
    owner: str,
    order: Path,
    sandbox: Path | None = None,
    external: str | None = None,
):
    """提交单票人工限价指令。卖出须指定扣减归属，买入独立归属 manual。"""
    from .contracts import OrderIntent

    ticket = OrderIntent.model_validate_json(order.read_bytes())
    r = _chosen(folder, sha256, sandbox, external, account_only=ticket.side == "sell")
    show(
        request(
            r,
            sha256,
            "manual",
            operator=getpass.getuser(),
            owner=owner,
            expected=expected,
            order=ticket,
        )
    )


@app.command()
def liquidate(
    folder: Path,
    sha256: str,
    expected: int,
    sales: Path,
    sandbox: Path | None = None,
    external: str | None = None,
):
    """按全部归属的 owner 与 order 明细发起整户限价退出。先独立确认普通原单和停单。"""
    from pydantic import TypeAdapter

    from .contracts import Sale

    r = _chosen(folder, sha256, sandbox, external, account_only=True)
    rows = TypeAdapter(list[Sale]).validate_json(sales.read_bytes())
    show(
        request(
            r,
            sha256,
            "liquidate",
            expected=expected,
            operator=getpass.getuser(),
            sales=rows,
        )
    )


@app.command()
def cancel(
    folder: Path,
    sha256: str,
    expected: int,
    ref: str,
    action: str,
    expires_at: str,
    sandbox: Path | None = None,
    external: str | None = None,
):
    """按原客户引用撤单，动作身份和期限独立。"""
    r = _chosen(folder, sha256, sandbox, external, account_only=True)
    show(
        request(
            r,
            sha256,
            "cancel",
            operator=getpass.getuser(),
            expected=expected,
            ref=ref,
            action=action,
            expires_at=expires_at,
        )
    )


@app.command()
def revoke(
    folder: Path,
    sha256: str,
    expected: int,
    owner: str,
    symbol: str,
    basis: str,
    reason: str,
    sandbox: Path | None = None,
    external: str | None = None,
):
    """显式撤回指定原仓的保护维护权，保留原挂单。"""
    r = _chosen(folder, sha256, sandbox, external, account_only=True)
    show(
        request(
            r,
            sha256,
            "revoke",
            expected=expected,
            owner=owner,
            symbol=symbol,
            basis=basis,
            reason=reason,
            operator=getpass.getuser(),
        )
    )


@app.command()
def feed(
    folder: Path, sha256: str, event: Path, sandbox: Annotated[Path, typer.Option()]
):
    """仅隔离本地撮合允许注入显式时间和行情。"""
    r = _chosen(folder, sha256, sandbox, None)
    show(request(r, sha256, "feed", **json.loads(event.read_text())))


@app.command()
def switch(
    folder: Path,
    sha256: str,
    expected: int,
    release: str,
    sandbox: Path | None = None,
    external: str | None = None,
):
    """本地或盈透模拟账户原进程换版，保留托管与限制。外部先停单、暂停并核平。"""
    r = _chosen(folder, sha256, sandbox, external)
    show(
        request(
            r,
            sha256,
            "switch",
            release_target=release,
            expected=expected,
            operator=getpass.getuser(),
        )
    )


@app.command()
def shutdown(
    folder: Path, sha256: str, sandbox: Path | None = None, external: str | None = None
):
    """暂停、停单、核清未决后关闭账户服务。"""
    r = _chosen(folder, sha256, sandbox, external, account_only=True)
    show(request(r, sha256, "shutdown"))
