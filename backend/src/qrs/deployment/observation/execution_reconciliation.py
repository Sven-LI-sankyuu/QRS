"""停单时签收 IBKR 已登记的股票逐笔原件。账户证明供就绪、交接与运行共同读取。"""

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from qrs.brokers.adapters.ibkr.execution_history import (
    ExecutionCoverageGap,
    ExecutionHistory,
    report_coverage,
)
from qrs.brokers.adapters.ibkr.ibkr_statements import deliver_statement
from qrs.deployment.controls.kill_switch import deployment_kill_switch
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.observation.broker_observation import account_database
from qrs.deployment.observation.market_closure import certify_closures
from qrs.deployment.observation.statement_sources import selected_sources
from qrs.io import read_json, sha256_file
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def contract_map(root, instance):
    """只认已提交日包内的只读核验，观察服务升级不会改变历史原件的归属。"""
    from datetime import date

    from qrs.deployment.observation.decision_journals import prior_strategy_review
    from qrs.deployment.releases.input_revisions import read_input_revisions

    contracts = {}
    seen = set()
    prior = None
    for revision in read_input_revisions(root / "session-inputs/input-updates"):
        ref = revision.inputs.get("broker_instruments")
        if not ref or not revision.publish_before or not revision.committed_at:
            continue
        path, digest = Path(ref["path"]), ref["sha256"]
        row = read_json(path)
        if not row.get("session") or not row.get("release_id"):
            continue
        at = datetime.fromisoformat(row["completed_at"])
        if (
            row.get("account_digest") != instance.account_digest
            or row.get("environment") != instance.environment
            or row.get("session") != revision.publish_before.date().isoformat()
            or row.get("order_submission") is not False
            or row.get("failures") != []
            or not at <= revision.committed_at < revision.publish_before
            or sha256_file(path) != digest
        ):
            raise ValueError("已提交的证券证明与账户、交易日或提交时间不符")
        if revision.strategy_id != instance.strategy_id:
            prior = prior or prior_strategy_review(root, instance)
            if (
                revision.strategy_id != prior["from_strategy"]
                or not prior.get("session")
                or revision.publish_before.date()
                >= date.fromisoformat(prior["session"])
            ):
                raise ValueError("历史证券证明不属于已核验交接前的原策略交易日")
        if digest in seen:
            continue
        seen.add(digest)
        identifiers = set()
        for m in row["verified"]:
            if m["sec_type"] != "STK" or m["multiplier"] != 1 or m["currency"] != "USD":
                continue
            key = (row["session"], m["symbol"])
            if key in contracts or m["con_id"] in identifiers:
                raise ValueError("当日核验合约映射不唯一")
            identifiers.add(m["con_id"])
            contracts[key] = (m["con_id"], at, digest)
    return contracts


def reconcile_history(settings, template, monitor, *, report=None):
    """显式模拟盘签收采用已有写锁。回执仅供诊断，使用方从账本读证。"""
    name = template.deployment_id
    registry = Deployments(settings)
    instance = registry.get(name)
    root = registry.directory(name)
    database = account_database(settings, instance)
    if not database.is_file():
        raise FileNotFoundError("找不到原账户账本")
    receipt = root / "execution-reconciliation.json"
    with exclusive_lock(database.with_suffix(".writer.lock")):
        try:
            result = _accept(settings, template, monitor, report=report)
        except Exception as exc:
            failure = dict(getattr(exc, "evidence", {}))
            failure.update(
                at=datetime.now(UTC).isoformat(),
                state="blocked",
                reason=str(exc)
                if isinstance(exc, ExecutionCoverageGap)
                else type(exc).__name__,
            )
            atomic_json(receipt, failure)
            raise
        atomic_json(receipt, dict(result, state="verified"))
        return result


def _accept(settings, template, monitor, *, report):
    """仅接受同一账户已登记的日度来源，额外原件必须显式交付给执行账本。"""
    name = monitor.deployment_id
    registry = Deployments(settings)
    instance = registry.get(name)
    if (
        template.deployment_id != name
        or not monitor.observation_only
        or monitor.execution_policy.allow_order_submission
        or {instance.environment, monitor.environment, template.environment}
        != {"paper"}
        or {instance.account_digest, template.account_digest}
        != {monitor.account_digest}
        or monitor.broker.kind != "ibkr"
        or template.broker.kind != "ibkr"
    ):
        raise ValueError("模拟账户、券商或观察权限不匹配")
    zone = template.broker.parameters["report_timezone"]
    start = template.observation.statement_start
    if not start or zone != template.broker.parameters["execution_timezone"]:
        raise ValueError("必须保留执行流水起点及一致的报表时区")
    since = start.astimezone(ZoneInfo(zone)).strftime("%Y%m%d")
    root = registry.directory(name)
    statements = settings.storage_root / "trading_statements"
    reports = statements / "paper" / instance.account_digest / "reports"
    database = account_database(settings, instance)
    with exclusive_lock(root / "execution-reports.lock"):
        if (
            registry.control(name)["state"] != "paused"
            or deployment_kill_switch(settings, name).status().state != "halted"
        ):
            raise PermissionError("离线签收仅在模拟账户暂停并停单时执行")
        paths = {}
        selection = root / "execution-sources.json"
        extra_sources = read_json(selection) if selection.exists() else []
        for item in [*selected_sources(settings, instance), *extra_sources]:
            digest = item["sha256"]
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("日报摘要格式错误")
            path = reports / digest
            receipt = read_json(path / "manifest.json")
            if (
                receipt["account_digest"] != instance.account_digest
                or receipt["sha256"] != digest
                or receipt["received_at"] != item["received_at"]
            ):
                raise ValueError("日报原件与登记不一致")
            if receipt["toDate"] >= since:
                paths[path / "report.xml"] = digest
        if report is not None:
            extra = deliver_statement(
                report, instance.account_digest, statements, environment="paper"
            )
            if extra["toDate"] < since:
                raise ValueError("交付期间早于执行流水起点")
            paths[Path(extra["xml_path"])] = extra["sha256"]
        broker = monitor.create_broker(settings)
        if (
            broker.allow_orders
            or broker.config.account_digest != instance.account_digest
        ):
            raise ValueError("券商只读身份不一致")
        history = ExecutionHistory(database, broker, None, zone)
        now = datetime.now(UTC)
        history.contracts = contract_map(root, instance)
        if paths:
            history.ingest_reports(paths, now)
        if report is not None and not any(
            v["sha256"] == extra["sha256"] for v in extra_sources
        ):
            extra_sources.append({key: extra[key] for key in ("sha256", "received_at")})
            atomic_json(selection, extra_sources)
        boundary = (
            now.astimezone(ZoneInfo(zone))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .astimezone(UTC)
        )
        closures = certify_closures(settings, instance, history, start, now)
        result = dict(
            at=now.isoformat(),
            market_closures=closures,
            statements_only=report_coverage(database, now),
            start=start.isoformat(),
            through=boundary.isoformat(),
            sources=sorted(paths.values()),
            coverage=report_coverage(
                database,
                now,
                paper_account=instance.account_digest,
                required_start=start,
            ),
        )
        if start < boundary:
            try:
                result["entries"] = len(
                    history.read(start, boundary, boundary, [], now, {})
                )
            except ExecutionCoverageGap as error:
                error.evidence = result
                raise
        return result
