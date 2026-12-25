"""本地模拟部署的单时段授权。绑定发布、日历与限时输入，沿用原账户锁和日志。"""

from datetime import datetime, timedelta
from pathlib import Path

from qrs.deployment.releases.input_revisions import require_session_input
from qrs.io import publish_json, read_json

SETTLEMENT_WINDOW = timedelta(minutes=1)


def session_terms(registry, manifest, day, digest, now):
    """从登记和交易所时钟重建授权上界，拒绝过期日包或越出原发布的证券。"""
    import exchange_calendars as calendars

    if (
        not manifest.execution_policy.session_scoped
        or manifest.broker.kind != "paper_sim"
    ):
        raise PermissionError("仅限显式声明按时段运行的本地模拟发布")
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
    grant = verified_grant(registry, manifest, day, now)
    if now < datetime.fromisoformat(grant["terms"]["opened"]):
        raise PermissionError("当日交易时段尚未开始")
    return grant


def verified_grant(registry, manifest, day, now):
    """发送前和只读展示共用授权核验，盘前可查，实际激活另验开盘。"""
    if datetime.fromisoformat(day).date().isoformat() != day:
        raise ValueError("时段身份必须为交易日")
    grant = read_json(_path(registry, manifest, day))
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
    inputs = {
        k: read_json(Path(ref["path"]))
        for k, ref in terms["revision"]["inputs"].items()
    }
    rule.preflight(
        inputs,
        terms["session"],
        datetime.fromisoformat(terms["opened"]),
        terms["revision"]["symbols"],
    )


if __name__ == "__main__":
    check_frozen_session()
