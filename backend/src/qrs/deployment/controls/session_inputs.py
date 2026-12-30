"""在模拟发布内绑定交易日历、控制版本、周期批准与限时输入，沿用原账户写锁。"""

from datetime import datetime, timedelta
from pathlib import Path

from qrs.deployment.releases.input_revisions import require_session_input
from qrs.io import publish_json, read_json

SETTLEMENT_WINDOW = timedelta(minutes=1)


def verified_inputs(terms):
    """用一次读取的原件核验摘要和解析，避免签收后换入另一份正文。"""
    import hashlib
    import json

    result = {}
    for key, ref in terms["revision"]["inputs"].items():
        content = Path(ref["path"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != ref["sha256"]:
            raise ValueError("时段输入内容已改变")
        result[key] = json.loads(content)
    return result


def session_contracts(factory, manifest, terms, checkpoint, *, verify=None):
    """按已签日包核定当日合约。组合保留旧合约与票号，新增必须在两层范围内。"""
    if not callable(getattr(factory, "session_instruments", None)):
        return manifest.symbols
    rule = factory(**manifest.strategy_parameters)
    positions = set()
    inherited = []
    if checkpoint:
        variables = checkpoint["variables"]
        rule.load_state(variables["rule_state"])
        positions = {
            key.removesuffix(".SMART")
            for key, quantity in variables["pos_data"].items()
            if quantity
        }
        inherited = [key.removesuffix(".SMART") for key in checkpoint["symbols"]]
        if any(
            key != name + ".SMART"
            for key, name in zip(checkpoint["symbols"], inherited, strict=True)
        ):
            raise ValueError("按日核验合约只支持美股 SMART 路由")
        if len(inherited) != len(set(inherited)) or not {
            ticket["request"]["symbol"] for ticket in checkpoint["tickets"].values()
        } <= set(inherited):
            raise ValueError("检查点缺少原始合约或包含重复合约")
    symbols = terms["revision"]["symbols"]
    day = rule.preflight(
        verified_inputs(terms),
        terms["session"],
        datetime.fromisoformat(terms["opened"]),
        symbols,
    )
    requested = tuple(rule.session_instruments(day))
    if (
        not requested
        or len(requested) != len(set(requested))
        or not positions <= set(requested) <= set(symbols) <= set(manifest.symbols)
        or not set(inherited) <= set(manifest.symbols)
    ):
        raise PermissionError("当日合约缺少原仓、超出授权或存在重复")
    if verify:
        verify(
            requested,
            datetime.fromisoformat(terms["opened"]),
            datetime.fromisoformat(terms["closed"]),
            factory.vnpy_template(),
        )
    return tuple(dict.fromkeys([*inherited, *requested]))


def validate_cycle(manifest):
    """周期限定单一模拟账户、连续交易所日期和独立保护期限。"""
    import exchange_calendars as calendars

    policy = manifest.execution_policy
    days = policy.cycle_sessions
    if (
        not days
        or manifest.environment != "paper"
        or manifest.broker.kind not in {"paper_sim", "ibkr"}
        or not policy.session_scoped
        or not policy.require_human_arm
        or not policy.allow_order_submission
        or not manifest.deployment_hook
        or not policy.authorization_expires_at
        or not policy.protection_expires_at
        or not manifest.symbols
    ):
        raise ValueError("周期需要独占模拟账户、时段输入、明确订单和存量保护期限")
    cal = calendars.get_calendar("XNYS")
    actual = tuple(
        t.date().isoformat() for t in cal.sessions_in_range(days[0], days[-1])
    )
    if days != actual or not actual:
        raise ValueError("周期交易日须连续且与交易所日历一致")
    last = cal.session_close(days[-1]).to_pydatetime()
    if (
        not last + SETTLEMENT_WINDOW
        <= policy.authorization_expires_at
        <= policy.protection_expires_at
    ):
        raise ValueError("最后时段缺少结算或保护授权")


def _cycle_path(registry, manifest):
    """与每日授权同目录保存批准原件。"""
    return _path(registry, manifest, "cycle")


def _cycle_binding(registry, manifest, *, preparing=False, switch=None, submit_at=None):
    """重验实际发送资格，暂停、换版、停单后不再沿用旧批准。"""
    from qrs.brokers.risk.stop import KillSwitchStore
    from qrs.deployment.controls.kill_switch import switch_database

    instance, control = registry.controlled(manifest.deployment_id)
    path = switch_database(registry.settings, instance)
    if switch is None:
        switch = KillSwitchStore(path)
    elif switch.database != path:
        raise PermissionError("周期控制库与账户不一致")
    state, sequence = switch.current()
    binding = read_json(
        registry.directory(instance.deployment_id)
        / "releases"
        / (manifest.release_id + ".json")
    )
    if (
        control["state"] != ("paused" if preparing else "active")
        or state.state != ("halted" if preparing else "armed")
        or submit_at is not None
        and (
            submit_at.tzinfo is None
            or submit_at < instance.started_at
            or instance.end_exclusive is not None
            and submit_at >= instance.end_exclusive
        )
        or instance.environment != "paper"
        or instance.account_digest != manifest.account_digest
        or instance.strategy_id != manifest.strategy_id
        or instance.calendar != "XNYS"
        or instance.timezone != "America/New_York"
        or binding["release_id"] != manifest.release_id
        or binding["deployment_id"] != instance.deployment_id
    ):
        raise PermissionError("周期账户、发布或运行控制不允许提交")
    return dict(
        deployment=instance.deployment_id,
        account=instance.account_digest,
        release=manifest.release_id,
        sha256=binding["sha256"],
        control=control["revision"],
        sequence=sequence,
        policy=manifest.execution_policy.model_dump(mode="json"),
        limits=manifest.risk_limits.model_dump(mode="json"),
        symbols=list(manifest.symbols),
    )


def approve_cycle(
    registry, manifest, release, *, operator, handoff, now, preparation=None
):
    """由现有人工入口一次签收冻结周期及到期接手安排，不改变部署或账户控制。"""
    import exchange_calendars as calendars

    from qrs.deployment.definition.manifest import load_deployment_manifest
    from qrs.deployment.releases.releases import verify_release

    validate_cycle(manifest)
    binding = _cycle_binding(registry, manifest, preparing=preparation is not None)
    verify_release(release, binding["sha256"])
    if load_deployment_manifest(release / "deployment.yaml") != manifest:
        raise PermissionError("周期授权与冻结清单不一致")
    opened = calendars.get_calendar("XNYS").session_open(
        manifest.execution_policy.cycle_sessions[0]
    )
    if (
        not operator.strip()
        or not handoff.strip()
        or now.tzinfo is None
        or now >= opened
    ):
        raise PermissionError("须在首日开盘前明确周期签收人和存量接手安排")
    approval = dict(
        binding=binding, operator=operator, handoff=handoff, approved_at=now.isoformat()
    )
    if preparation is not None:
        from .strategy_transfer import seal_preparation

        return seal_preparation(registry, manifest, release, approval, preparation)
    publish_json(_cycle_path(registry, manifest), approval)
    return approval


def checked_cycle(registry, manifest, *, switch=None, submit_at=None):
    """每次写出及派生前核对原批准，未获授权、撤权或控制改变均明确失败。"""
    path = _cycle_path(registry, manifest)
    approval = read_json(path)
    if path.with_suffix(".revoked").exists():
        raise PermissionError("周期已撤销或控制版本改变")
    binding = _cycle_binding(registry, manifest, switch=switch, submit_at=submit_at)
    if "preparation" in approval:
        if "continuation" in approval:
            raise PermissionError("不可混用准备与接续凭证")
        from .strategy_transfer import verify_activation

        verify_activation(path, approval, binding)
    elif approval["binding"] != binding:
        raise PermissionError("周期已撤销或控制版本改变")
    elif "continuation" in approval:
        from .startup_recovery import verify_continuation

        verify_continuation(path, approval, binding)
    elif "repair" in approval:
        from .cycle_repair import verify_repaired_cycle

        verify_repaired_cycle(path, approval, binding)
    return approval


def derive_session(registry, manifest, day, now):
    """只从已批准周期派生唯一凭证，不能重签或替换同日输入。"""
    import exchange_calendars as calendars

    from qrs.deployment.releases.input_revisions import read_input_revisions

    approval = checked_cycle(registry, manifest)
    if (
        day not in manifest.execution_policy.cycle_sessions
        or now < datetime.fromisoformat(approval["approved_at"])
    ):
        raise PermissionError("交易日或时钟超出已批准周期")
    calendar = calendars.get_calendar("XNYS")
    opened = calendar.session_open(day).to_pydatetime()
    if now.astimezone(calendar.tz).date().isoformat() != day:
        raise PermissionError("只能派生当前交易日凭证")
    days = manifest.execution_policy.cycle_sessions
    index = days.index(day)
    inherited = approval.get("repair", {}).get("closed_session")
    if inherited and day <= inherited:
        raise PermissionError("已结算的原时段不得再签发")
    if (
        index
        and days[index - 1] != inherited
        and not _path(registry, manifest, days[index - 1]).is_file()
    ):
        raise PermissionError("前一交易日未签收，禁止跳日")
    folder = registry.directory(manifest.deployment_id) / "session-inputs"
    candidates = [
        row
        for row in read_input_revisions(folder)
        if row.publish_before == opened and row.strategy_id == manifest.strategy_id
    ]
    if len(candidates) != 1:
        raise ValueError("当日日包缺失或不唯一")
    path = _path(registry, manifest, day)
    terms = session_terms(registry, manifest, day, candidates[0].digest, now)
    if not path.exists():
        if now >= opened:
            raise PermissionError("盘前未绑定当日日包，不允许开盘后补签")
        try:
            publish_json(
                path,
                dict(
                    terms=terms,
                    cycle=approval,
                    operator=approval["operator"],
                    granted_at=now.isoformat(),
                ),
            )
        except FileExistsError:
            pass
    grant = verified_grant(registry, manifest, day, now)
    if grant["terms"] != terms:
        raise PermissionError("当日已签收其他日包")
    return grant


def session_terms(registry, manifest, day, digest, now):
    """从登记和交易所时钟重建授权上界，拒绝过期日包或越出原发布的证券。"""
    import exchange_calendars as calendars

    if not manifest.execution_policy.session_scoped or (
        manifest.broker.kind != "paper_sim"
        and not (
            manifest.broker.kind == "ibkr" and manifest.execution_policy.cycle_sessions
        )
    ):
        raise PermissionError("仅限显式声明按时段运行的本地模拟发布")
    if (
        manifest.execution_policy.cycle_sessions
        and day not in manifest.execution_policy.cycle_sessions
    ):
        raise PermissionError("超出周期批准的交易日")
    instance = registry.get(manifest.deployment_id)
    folder = registry.directory(instance.deployment_id)
    binding = read_json(folder / "releases" / (manifest.release_id + ".json"))
    if (
        instance.environment != "paper"
        or instance.account_digest != manifest.account_digest
        or instance.strategy_id != manifest.strategy_id
        or binding["deployment_id"] != instance.deployment_id
        or binding["release_id"] != manifest.release_id
        or instance.calendar != "XNYS"
        or instance.timezone != "America/New_York"
    ):
        raise PermissionError("模拟授权的账户、交易日历或发布不符")
    calendar = calendars.get_calendar(instance.calendar)
    opened = calendar.session_open(day).to_pydatetime()
    closed = calendar.session_close(day).to_pydatetime()
    if (
        opened.date().isoformat() != day
        or now >= closed + SETTLEMENT_WINDOW
        or closed > manifest.execution_policy.authorization_expires_at
    ):
        raise PermissionError("交易日不在授权范围内")
    revision = require_session_input(
        folder / "session-inputs", digest, manifest.strategy_id, opened, now
    )
    if manifest.execution_policy.cycle_sessions:
        from qrs.deployment.releases.input_revisions import read_input_revisions

        same_day = [
            row.digest
            for row in read_input_revisions(folder / "session-inputs")
            if row.publish_before == opened and row.strategy_id == manifest.strategy_id
        ]
        if same_day != [digest]:
            raise ValueError("周期当日日包缺失或不唯一")
    if not revision.symbols or not set(revision.symbols) <= set(manifest.symbols):
        raise PermissionError("时段输入标的超出发布范围或为空")
    return dict(
        deployment_id=instance.deployment_id,
        account_digest=instance.account_digest,
        release_id=manifest.release_id,
        release_sha256=binding["sha256"],
        calendar=instance.calendar,
        session=day,
        opened=opened.isoformat(),
        closed=closed.isoformat(),
        revision=revision.model_dump(mode="json"),
    )


def _path(registry, manifest, day) -> Path:
    """同一发布每个交易日只能签发一次。"""
    return (
        registry.directory(manifest.deployment_id)
        / "session-grants"
        / manifest.release_id
        / (day + ".json")
    )


def authorize_session(registry, manifest, day, digest, *, now, operator, release=None):
    """显式签发本地模拟时段，保留原停单和生命周期。"""
    if manifest.execution_policy.cycle_sessions:
        raise PermissionError("周期发布只能从明确批准的周期派生当日凭证")
    if not operator.strip() or now.tzinfo is None:
        raise ValueError("时段授权缺少操作人或明确时钟")
    terms = session_terms(registry, manifest, day, digest, now)
    if now >= datetime.fromisoformat(terms["closed"]):
        raise PermissionError("截止后不能补签时段授权")
    if manifest.deployment_hook:
        if not release:
            raise PermissionError("持续时段授权须在核验过的发布内完成盘前检查")
        preflight_release(registry, Path(release), terms, manifest)
    grant = dict(terms=terms, operator=operator, granted_at=now.isoformat())
    publish_json(_path(registry, manifest, day), grant)
    return grant


def current_session(session):
    """启动前重读授权和日包。启动后只允许本次冻结的开闭区间。"""
    now = session.clock.now()
    day = now.astimezone(session.timezone).date().isoformat()
    registry, manifest = session.registry, session.manifest
    if manifest.execution_policy.cycle_sessions:
        derive_session(registry, manifest, day, now)
    grant = verified_grant(registry, manifest, day, now)
    if not manifest.execution_policy.cycle_sessions and now < datetime.fromisoformat(
        grant["terms"]["opened"]
    ):
        raise PermissionError("当日交易时段尚未开始")
    return grant


def verified_grant(registry, manifest, day, now):
    """发送前和只读展示共用授权核验，盘前可查，实际激活另验开盘。"""
    if datetime.fromisoformat(day).date().isoformat() != day:
        raise ValueError("时段身份必须为交易日")
    grant = read_json(_path(registry, manifest, day))
    if manifest.execution_policy.cycle_sessions:
        cycle = checked_cycle(registry, manifest)
        inherited = (
            ("continuation" in cycle or "repair" in cycle)
            and day == manifest.execution_policy.cycle_sessions[0]
            and grant["granted_at"] == cycle["approved_at"]
        )
        if (
            grant.get("cycle") != cycle
            or cycle.get("repair", {}).get("closed_session") == day
            or grant["operator"] != cycle["operator"]
            or not inherited
            and datetime.fromisoformat(grant["granted_at"])
            >= datetime.fromisoformat(grant["terms"]["opened"])
            or datetime.fromisoformat(grant["granted_at"])
            < datetime.fromisoformat(cycle["approved_at"])
        ):
            raise PermissionError("时段凭证与周期批准不一致")
    terms = session_terms(
        registry, manifest, day, grant["terms"]["revision"]["digest"], now
    )
    if (
        grant["terms"] != terms
        or datetime.fromisoformat(grant["granted_at"])
        >= datetime.fromisoformat(terms["closed"])
        or not grant["operator"].strip()
        or not datetime.fromisoformat(terms["revision"]["committed_at"])
        <= datetime.fromisoformat(grant["granted_at"])
        <= now
    ):
        raise PermissionError("授权、输入或交易时段不符")
    return grant


def preflight_release(registry, release, terms, manifest):
    """仅在已登记的冻结副本中检查规则，不让主进程加载另一版本插件。"""
    import json
    import os
    import subprocess
    import sys

    from qrs.deployment.definition.manifest import load_deployment_manifest
    from qrs.deployment.releases.releases import verify_release

    release = release.resolve()
    verify_release(release, terms["release_sha256"])
    if manifest != load_deployment_manifest(release / "deployment.yaml"):
        raise PermissionError("待授权清单与冻结发布不同")
    source = release / "backend/src"
    env = dict(
        os.environ,
        PYTHONPATH=str(source),
        QRS_RELEASE_ROOT=str(release),
        PYTHONDONTWRITEBYTECODE="1",
        QRS_PLUGIN_PATHS="",
    )
    env.pop("QRS_FROZEN_PLUGIN_SNAPSHOT", None)
    subprocess.run(
        [sys.executable, "-m", "qrs.deployment.controls.session_inputs"],
        input=json.dumps(
            dict(terms=terms, folder=str(registry.directory(manifest.deployment_id)))
        ),
        text=True,
        cwd=source,
        env=env,
        check=True,
    )


def check_frozen_session():
    """读取最后一份策略状态，只读核实当日范围与规则所需特征。"""
    import json
    import os
    import sys

    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.deployment.definition.manifest import load_deployment_manifest
    from qrs.storage.event_journal import EventJournal
    from qrs.strategy.definition.registry import get_strategy

    payload = json.load(sys.stdin)
    terms = payload["terms"]
    folder = Path(payload["folder"])
    root = Path(os.environ["QRS_RELEASE_ROOT"])
    if not Path(__file__).is_relative_to(root):
        raise PermissionError("必须使用冻结发布检查时段")
    manifest = load_deployment_manifest(root / "deployment.yaml")
    _, factory, _ = get_strategy(manifest.strategy_id)
    if not hasattr(factory, "preflight"):
        return
    rule = factory(**manifest.strategy_parameters)
    journal = folder / "journals" / manifest.release_id
    if (journal / "events.sqlite3").exists():
        identity = JournalIdentity.model_validate(read_json(journal / "run.json"))
        saved = EventJournal(identity, journal, readonly=True).latest_payload(
            "vnpy_checkpoint"
        )
        if saved:
            rule.load_state(saved["variables"]["rule_state"])
    inputs = verified_inputs(terms)
    rule.preflight(
        inputs,
        terms["session"],
        datetime.fromisoformat(terms["opened"]),
        terms["revision"]["symbols"],
    )


if __name__ == "__main__":
    check_frozen_session()
