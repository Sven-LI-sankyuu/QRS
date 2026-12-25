"""只读核验旧报告、传输回执与人工侧证，并建立可重建的历史查询索引。

归档读取不创建或修改 notifications 目录。旧未知回执保留其传输事实，
只有经过原文摘要核验的人工侧证可以派生为送达。
"""

import hashlib
import json
import re
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.observation.account_report import account_event
from qrs.io import read_json, sha256_file
from qrs.notifications.store import NotificationStore

from .notification_content_migration import index_frozen_content, normalize_report


def _notification_store(root: Path) -> Path:
    """定位各个接收范围共同使用的通知存储。"""
    return root.parent.parent if root.parent.name == "scopes" else root


def _delivery(root: Path, delivery_id: str) -> Path:
    """以固定摘要格式限定本通知范围内的投递目录。"""
    if re.fullmatch(r"[a-f0-9]{32}", delivery_id) is None:
        raise ValueError("delivery-id必须是32位小写摘要")
    return root / "deliveries" / delivery_id


def _message(path: Path) -> dict[str, Any]:
    """读取单条消息导出或官方单条查询响应，拒绝错误和多条歧义。"""
    value = read_json(path)
    if "code" in value:
        if type(value["code"]) is not int or value["code"] != 0:
            raise ValueError("消息查询证据未成功")
        items = value["data"]["items"]
        if len(items) != 1:
            raise ValueError("核对证据必须恰好包含一条消息")
        value = items[0]
    return value


def effective_delivery(root: Path, row: dict[str, Any]) -> dict[str, Any]:
    """合并传输、取消和侧证，取消不改写原始尝试及已确认送达。"""
    result = _confirmed_delivery(root, row)
    if result["state"] in {"unknown", "superseded_unknown"}:
        result = _recorded_transport(root, result)
    path = root / "deliveries" / row["delivery_id"] / "cancellation.json"
    if not path.exists():
        return result
    cancellation = read_json(path)
    if any(cancellation[key] != row[key] for key in ("delivery_id", "report_id")):
        raise ValueError("投递取消事实与报告身份冲突")
    state = result["state"]
    return {
        **result,
        "suppressed": True,
        "expired_reason": cancellation["expired_reason"],
        "superseded_by": cancellation.get("superseded_by"),
        "state": "expired"
        if state == "pending"
        else "superseded_unknown"
        if state == "unknown"
        else state,
    }


def _recorded_transport(root: Path, row: dict[str, Any]) -> dict[str, Any]:
    """复核同一次尝试已落盘的结果，补回中断前未同步到 status 的事实。"""
    directory = _delivery(root, row["delivery_id"])
    attempt_count = row["attempt_count"]
    if type(attempt_count) is not int or attempt_count < 1:
        raise ValueError("未知投递缺少合法的尝试编号")
    attempts = list(directory.glob(f"attempt-{attempt_count:02d}-*.json"))
    if len(attempts) > 1:
        raise ValueError("同一次尝试存在多份物理回执")
    if attempts:
        attempt = read_json(attempts[0])
        if any(
            attempt.get(key) != row.get(key) for key in ("scope_id", "deployment_id")
        ):
            raise ValueError("物理回执与投递范围不一致")
        result = _replay_result(row, attempt)
        if result is not None:
            return result

    report = read_json(root / "reports" / f"{row['report_id']}.json")
    if not any(ref.get("shared_delivery") for ref in report.get("source_refs", [])):
        return row
    intent = read_json(directory / "intent.json")
    page = intent["page"]
    if type(page) is not int or page < 1:
        raise ValueError("共享回执的发送页编号无效")
    identity = hashlib.sha256(
        f"{row['report_id']}:{intent['channel']}:{page - 1}".encode()
    ).hexdigest()[:32]
    if (
        identity != row["delivery_id"]
        or intent["delivery_id"] != identity
        or intent["report_id"] != row["report_id"]
        or report["report_id"] != row["report_id"]
    ):
        raise ValueError("共享回执与发送意图身份不一致")
    notifications = _notification_store(root)
    shared = notifications / "shared-deliveries" / identity / "status.json"
    if not shared.is_file():
        return row
    candidate = read_json(shared)
    if any(candidate.get(key) is not None for key in ("scope_id", "deployment_id")) or (
        candidate.get("audience") != intent.get("audience")
    ):
        raise ValueError("共享回执未绑定共同受众")
    if candidate["attempt_count"] != attempt_count:
        # 其他范围可能已经进行了下一次明确可重试的投递，不能用于证明本次尝试。
        return row
    result = _replay_result(row, candidate)
    if result is None or result["state"] == "pending":
        return row if result is None else result
    return result | {
        "shared_receipt": str(Path("notifications") / shared.relative_to(notifications))
    }


def _replay_result(
    row: dict[str, Any], receipt: dict[str, Any]
) -> dict[str, Any] | None:
    """只从同报告同编号的明确渠道事实推进读投影。"""
    for key in ("delivery_id", "report_id", "attempt_count"):
        if receipt[key] != row[key] or type(receipt[key]) is not type(row[key]):
            raise ValueError(f"回执 {key} 与原尝试不一致")
    state = receipt["state"]
    if state == "unknown":
        return None
    if state == "sent":
        code = receipt.get("provider_code")
        if not ((type(code) is int and code == 0) or code == "0"):
            raise ValueError("尝试声明送达但缺少飞书成功码 0")
    elif state in {"pending", "failed"}:
        if not isinstance(receipt.get("error_type"), str) or not receipt["error_type"]:
            raise ValueError("尝试缺少明确的投递拒绝原因")
        if state == "pending" and row["state"] == "superseded_unknown":
            return None
    else:
        raise ValueError(f"无法从尝试恢复未知回执状态: {state}")
    times = ("updated_at", "next_attempt_at") if state == "pending" else ("updated_at",)
    if any(datetime.fromisoformat(receipt[key]).tzinfo is None for key in times):
        raise ValueError("渠道回执缺少带时区的时间")
    fields = ("state", "updated_at", "next_attempt_at", "provider_code", "error_type")
    return row | {key: receipt[key] for key in fields if key in receipt}


def _confirmed_delivery(root: Path, row: dict[str, Any]) -> dict[str, Any]:
    """返回经侧证校验的派生送达状态，原传输结果与渠道业务码保持可辨认。"""
    delivery_id = row["delivery_id"]
    confirmation = root / "receipt-confirmations" / delivery_id / "confirmation.json"
    if not confirmation.exists():
        if row.get("confirmation_kind"):
            raise ValueError("已消费的确认侧证缺失")
        return row
    record = read_json(confirmation)
    if row.get("confirmation_sha256") and row["confirmation_sha256"] != sha256_file(
        confirmation
    ):
        raise ValueError("已经消费的确认侧证摘要改变")
    directory = _delivery(root, delivery_id)
    original = read_json(directory / "status.json")
    if (
        record.get("schema_version") != "notification-receipt-confirmation-1.0"
        or record["confirmation_kind"] != "human_verified_message"
    ):
        raise ValueError("确认侧证版本或类型不符")
    if (
        original["state"] not in {"unknown", "superseded_unknown"}
        or record["delivery_id"] != delivery_id
        or record["report_id"] != row["report_id"]
    ):
        raise ValueError("确认侧证与原投递身份不符")
    files = {
        directory / "intent.json": record["intent_sha256"],
        directory / "status.json": record["transport_status_sha256"],
        root / "reports" / f"{row['report_id']}.json": record["report_sha256"],
        confirmation.parent / "message-evidence.json": record["evidence_sha256"],
    }
    attempts = record["attempts_sha256"]
    if (
        not isinstance(attempts, dict)
        or not attempts
        or any(
            Path(name).name != name or not name.startswith("attempt-")
            for name in attempts
        )
    ):
        raise ValueError("确认侧证的尝试文件清单无效")
    files.update({directory / name: digest for name, digest in attempts.items()})
    if any(
        not path.is_file() or sha256_file(path) != digest
        for path, digest in files.items()
    ):
        raise ValueError("确认侧证关联的原始事实摘要不符")
    message = _message(confirmation.parent / "message-evidence.json")
    if (
        message["message_id"] != record["message_id"]
        or message["chat_id"] != record["chat_id"]
    ):
        raise ValueError("确认侧证的具体消息身份与原文不符")
    return dict(
        original,
        state="sent",
        transport_state=original["state"],
        confirmation_kind=record["confirmation_kind"],
        confirmed_message_id=record["message_id"],
        confirmed_at=record["confirmed_at"],
        confirmation_file=str(confirmation),
        confirmation_sha256=sha256_file(confirmation),
    )


def report_belongs(
    settings: Settings, root: Path, report: dict[str, Any], deployment_id: str
) -> bool:
    """核对明确 Trading、Run 或事故影响列表，旧全局事故仅限原单账户。"""
    if report.get("deployment_id"):
        return report["deployment_id"] == deployment_id
    if report.get("run_id"):
        return False
    affected = {
        value
        for ref in report.get("source_refs", [])
        for value in ref.get("affected_deployment_ids", [])
    }
    if affected:
        return deployment_id in affected
    scope = root / "scope.json"
    if scope.exists():
        value = read_json(scope)
        return value.get("deployment_id") == deployment_id or value.get(
            "deployment_ids"
        ) == [deployment_id]
    consumers = list((root / "consumers").glob("trading-*.json"))
    return len(consumers) == 1 and consumers[0].stem == f"trading-{deployment_id}"


def report_paths(settings: Settings) -> list[Path]:
    """枚举已提交报告；调用者仍须核对本次查询的 Run 或 Trading。"""
    root = settings.storage_root / "notifications"
    return [
        *sorted((root / "reports").glob("*.json")),
        *sorted((root / "scopes").glob("*/reports/*.json")),
    ]


def index_archive(settings: Settings, database: Path | None = None) -> dict[str, int]:
    """明确运行一次归档登记，逐份核对有效回执并拒绝覆盖已登记的不同事实。"""
    store = NotificationStore(database or settings.storage_root / "notifications.db")
    registry = Deployments(settings)
    instances = registry.all()
    count = 0
    reports = set()
    base = settings.storage_root / "notifications"
    paths = [
        *base.glob("deliveries/*/status.json"),
        *base.glob("scopes/*/deliveries/*/status.json"),
    ]
    for path in sorted(paths):
        root = path.parent.parent.parent
        original = read_json(path)
        delivery = effective_delivery(root, original)
        report_path = root / "reports" / f"{delivery['report_id']}.json"
        report = normalize_report(read_json(report_path))
        owner = next(
            (item for item in instances if item.deployment_id == report.deployment_id),
            None,
        )
        if owner:
            report = report.model_copy(update={"deployment_id": owner.deployment_id})
        affected = sorted(
            {
                value
                for ref in report.source_refs
                for value in ref.get("affected_deployment_ids", [])
            }
        )
        if owner is None:
            affected = sorted(
                set(affected)
                | {
                    item.deployment_id
                    for item in instances
                    if report_belongs(
                        settings,
                        root,
                        report.model_dump(mode="json"),
                        item.deployment_id,
                    )
                }
            )
        kind = report.kind
        category = (
            "health_alert"
            if "health" in kind or "incident" in kind or "recovery" in kind
            else "market_watch"
            if kind.startswith("market")
            else "order"
            if kind == "event"
            else "periodic_report"
        )
        event = account_event(
            report,
            key="archive:" + delivery["delivery_id"],
            category=category,
            environment=owner.environment if owner else "platform",
            metadata={
                "archived": True,
                "affected_deployment_ids": affected,
                "source_report_sha256": sha256_file(report_path),
                "source_receipt_sha256": sha256_file(path),
                "original_state": original["state"],
                "effective_state": delivery["state"],
                "transport_state": delivery.get("transport_state", original["state"]),
                "confirmation_kind": delivery.get("confirmation_kind"),
            },
            created_at=datetime.fromisoformat(report.as_of),
        )
        with closing(store.connect(readonly=True)) as db:
            existing = db.execute(
                "SELECT payload_json FROM events WHERE event_id=?", (event.event_id,)
            ).fetchone()
        if existing:
            old_meta = json.loads(existing[0])["payload"]["metadata"]
            for field in ("source_report_sha256", "source_receipt_sha256"):
                if old_meta.get(field) != event.payload.metadata[field]:
                    raise ValueError("已索引历史记录的来源摘要改变")
        else:
            store.emit_event(event, [], reason="archive_readonly")
        state = (
            delivery["state"]
            if delivery["state"] in {"sent", "failed", "unknown"}
            else "unknown"
            if delivery["state"] in {"superseded_unknown", "sending"}
            else "failed"
        )
        error = {
            "code": "legacy_read_only",
            "original_state": original["state"],
            "message": delivery.get("error_type"),
            "provider_code": delivery.get("provider_code"),
        }
        values = (
            delivery["delivery_id"],
            event.event_id,
            "archive:" + str(root.relative_to(base) or "root"),
            event.dedupe_key,
            state,
            delivery["attempt_count"],
            None,
            None,
            json.dumps(error, ensure_ascii=False, sort_keys=True),
            delivery.get("confirmed_message_id"),
            None,
            delivery.get("confirmed_at"),
            datetime.fromisoformat(delivery["updated_at"]).astimezone(UTC).isoformat(),
        )
        with closing(store.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            old = connection.execute(
                "SELECT * FROM deliveries WHERE delivery_id=?",
                (delivery["delivery_id"],),
            ).fetchone()
            if old is not None and tuple(old) != (*values, None, None, None):
                raise ValueError("历史归档索引与已登记事实不一致")
            connection.execute(
                "INSERT OR IGNORE INTO deliveries VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL)",
                values,
            )
            connection.commit()
        count += 1
        reports.add(report.report_id)
    index_frozen_content(settings)
    return {"deliveries": count, "reports": len(reports)}
