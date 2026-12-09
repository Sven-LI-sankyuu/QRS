"""比较 IBKR 实际账本和本地预期账本并生成持久化差异。

券商快照决定账户实际状态。本地预期保留策略意图和成交推导结果，两侧分别保存，
任何对账都不会用一侧静默覆盖另一侧。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, model_serializer, model_validator

from qrs.contracts import StrictModel


class ReconciliationSeverity(StrEnum):
    """描述差异对新增交易权限的影响。"""

    WARNING = "warning"
    CRITICAL = "critical"


class ExpectedBrokerOrder(StrictModel):
    """表示已经提交且预期仍在券商活动的订单。"""

    intent_id: str = Field(min_length=1)
    con_id: int = Field(gt=0)
    side: Literal["BUY", "SELL"]
    quantity: float = Field(gt=0)
    terms: dict[str, Any] = Field(default_factory=dict)


class ExpectedBrokerLedger(StrictModel):
    """表示从本地意图和成交事件确定性重建的预期状态。"""

    positions: dict[int, float] = Field(default_factory=dict)
    active_orders: list[ExpectedBrokerOrder] = Field(default_factory=list)
    execution_ids: set[str] = Field(default_factory=set)
    cash_by_currency: dict[str, float] = Field(default_factory=dict)
    equity: float | None = None
    available_funds: float | None = None
    accepted_external_position_con_ids: set[int] = Field(default_factory=set)
    accepted_external_order_refs: set[str] = Field(default_factory=set)

    @model_validator(mode="after")
    def validate_positions(self) -> ExpectedBrokerLedger:
        """要求合约身份和数量均可用于精确核对。"""
        if any(con_id <= 0 for con_id in self.positions):
            raise ValueError("预期持仓 conId 必须为正整数")
        return self


class BrokerReconciliationDifference(StrictModel):
    """保存一个远程实际值与本地预期值之间的结构化差异。"""

    difference_id: str = Field(min_length=1)
    category: Literal["position", "order", "execution", "cash", "equity"]
    field: str = Field(min_length=1)
    identity: str = Field(min_length=1)
    expected: Any
    actual: Any
    tolerance: float = Field(ge=0)
    severity: ReconciliationSeverity
    observed_at: datetime
    explanation: str | None = None
    authorization_sha256: str | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_difference(self, handler: Any) -> dict[str, Any]:
        """旧对账原文保持字段一致，明确确认时才附带来源。"""
        value = handler(self)
        for field in ("explanation", "authorization_sha256"):
            if value[field] is None:
                value.pop(field)
        return value


class BrokerReconciliationReport(StrictModel):
    """汇总一次完整券商快照的对账结果和两侧账本摘要。"""

    schema_version: Literal["1.0"] = "1.0"
    account_digest: str = Field(min_length=1)
    observed_at: datetime
    status: Literal["reconciled", "warning", "degraded"]
    differences: list[BrokerReconciliationDifference]
    broker_positions: dict[int, float]
    expected_positions: dict[int, float]
    broker_active_order_refs: list[str]
    expected_active_order_refs: list[str]


def reconciliation_blocks(report: dict[str, Any] | None) -> bool:
    """只有完整且全部为警告的对账可以继续运行，缺失与严重差异继续阻断。"""
    return (
        not isinstance(report, dict)
        or report.get("status")
        not in {
            "reconciled",
            "warning",
        }
        or any(
            row.get("severity") != "warning" for row in report.get("differences", [])
        )
    )


def same_order_term(field: str, expected: Any, actual: Any) -> bool:
    """仅归一化可以严格解析为同一时刻的委托有效期。"""
    if expected == actual:
        return True
    if (
        field != "good_till_date"
        or not isinstance(expected, str)
        or not isinstance(actual, str)
    ):
        return False

    def moment(value: str) -> datetime:
        """解析明确时区的 IBKR 时间，不采用进程默认时区。"""
        if len(value) == 17 and value[8] == "-":
            return datetime.strptime(value, "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC)
        date_time, zone = value.rsplit(" ", 1)
        return datetime.strptime(date_time, "%Y%m%d %H:%M:%S").replace(
            tzinfo=ZoneInfo(zone)
        )

    try:
        return moment(expected) == moment(actual)
    except (ValueError, ZoneInfoNotFoundError):
        return False


def reconciliation_reason(report: BrokerReconciliationReport) -> str:
    """公开对账差异摘要，只输出金额、合法币种及类别数量，不暴露账户或订单身份。"""

    def amount(value: Any) -> Decimal | None:
        """把有限金额转换为十进制数，无效或缺失值保持缺失。"""
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
        return number if number.is_finite() else None

    labels = {
        "cash_balance": "现金",
        "available_funds": "可用资金",
        "equity": "账户净值",
    }
    categories = {
        "cash": "现金",
        "equity": "净值",
        "position": "持仓",
        "order": "委托",
        "execution": "成交",
    }
    reasons, counts = [], {}
    for row in report.differences:
        if row.category in {"cash", "equity"} and row.field in labels:
            currency = (
                row.identity
                if len(row.identity) == 3
                and row.identity.isascii()
                and row.identity.isalpha()
                and row.identity.isupper()
                else ""
            )
            before, after = amount(row.expected), amount(row.actual)
            expected_text = format(before, "f") if before is not None else "缺失"
            broker_text = format(after, "f") if after is not None else "缺失"
            text = (
                f"{currency}{labels[row.field]}：期望 {expected_text}，"
                f"券商 {broker_text}"
            )
            if before is not None and after is not None:
                text += f"，差额 {after - before:+f}"
            reasons.append(text)
        else:
            counts[row.category] = counts.get(row.category, 0) + 1
    reasons.extend(
        f"{categories[category]}差异 {count} 项"
        for category, count in sorted(counts.items())
    )
    return "；".join(reasons)


def _difference(
    category: Literal["position", "order", "execution", "cash", "equity"],
    field: str,
    identity: str,
    expected: Any,
    actual: Any,
    tolerance: float,
    severity: ReconciliationSeverity,
    observed_at: datetime,
) -> BrokerReconciliationDifference:
    """创建身份稳定的单项对账差异。"""
    import hashlib
    import json

    source = json.dumps(
        [category, field, identity, expected, actual],
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        default=str,
    )
    return BrokerReconciliationDifference(
        difference_id=hashlib.sha256(source.encode()).hexdigest(),
        category=category,
        field=field,
        identity=identity,
        expected=expected,
        actual=actual,
        tolerance=tolerance,
        severity=severity,
        observed_at=observed_at,
    )


def broker_position_quantities(snapshot: dict[str, Any]) -> dict[int, float]:
    """提取证券及衍生品数量；CASH 外汇虚拟持仓由分币种现金对账。"""
    result: dict[int, float] = {}
    seen: set[int] = set()
    for row in snapshot["positions"]:
        con_id = int(row["contract"]["conId"])
        if con_id in seen:
            raise ValueError("IBKR 快照含重复持仓 conId")
        seen.add(con_id)
        if row["contract"].get("secType") == "CASH":
            for currency in (row["contract"]["symbol"], row["contract"]["currency"]):
                if f"$LEDGER-CashBalance:{currency}" not in snapshot["account_values"]:
                    raise ValueError("外汇虚拟持仓缺少对应币种的实际现金")
            continue
        result[con_id] = float(row["quantity"])
    return result


def reconcile_broker_snapshot(
    snapshot: dict[str, Any],
    expected: ExpectedBrokerLedger,
    *,
    cash_absolute_tolerance: float,
    cash_relative_tolerance: float,
    observed_at: datetime | None = None,
    cash_warning: dict[str, Any] | None = None,
) -> BrokerReconciliationReport:
    """精确核对持仓、活动订单和成交，并按容差核对资金。"""
    if snapshot.get("schema_version") != "ibkr-snapshot-1.0":
        raise ValueError("不支持的 IBKR 快照 Schema")
    queries = snapshot.get("account", {}).get("broker_queries", {})
    if queries.get("completed_orders") == "not_requested" and (
        expected.active_orders
        or expected.execution_ids
        or expected.accepted_external_order_refs
    ):
        raise ValueError("已有本地订单或成交归属，对账必须查询已结束委托历史")
    if snapshot.get("state") != "DISARMED":
        raise ValueError("券商快照必须在禁止下单状态采集")
    if cash_absolute_tolerance < 0 or not 0 <= cash_relative_tolerance <= 1:
        raise ValueError("资金对账容差无效")
    now = observed_at or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("对账时刻必须包含时区")
    broker_positions = broker_position_quantities(snapshot)
    differences: list[BrokerReconciliationDifference] = []
    all_con_ids = sorted(set(expected.positions) | set(broker_positions))
    for con_id in all_con_ids:
        expected_quantity = expected.positions.get(con_id, 0.0)
        broker_quantity = broker_positions.get(con_id, 0.0)
        if (
            broker_quantity != expected_quantity
            and con_id not in expected.accepted_external_position_con_ids
        ):
            differences.append(
                _difference(
                    "position",
                    "quantity",
                    str(con_id),
                    expected_quantity,
                    broker_quantity,
                    0,
                    ReconciliationSeverity.CRITICAL,
                    now,
                )
            )

    broker_orders: dict[str, dict[str, Any]] = {}
    for order in snapshot["open_orders"]:
        reference = str(order.get("order_ref") or "")
        if not reference:
            reference = f"external:{order['client_id']}:{order['order_id']}"
        if reference in broker_orders:
            raise ValueError("IBKR 快照含重复活动订单身份")
        broker_orders[reference] = order
    expected_orders = {row.intent_id: row for row in expected.active_orders}
    if len(expected_orders) != len(expected.active_orders):
        raise ValueError("本地预期活动订单 intent_id 重复")
    for reference in sorted(set(expected_orders) | set(broker_orders)):
        if reference in expected.accepted_external_order_refs:
            continue
        expected_order = expected_orders.get(reference)
        broker_order = broker_orders.get(reference)
        if expected_order is None or broker_order is None:
            differences.append(
                _difference(
                    "order",
                    "identity",
                    reference,
                    expected_order.model_dump(mode="json") if expected_order else None,
                    broker_order,
                    0,
                    ReconciliationSeverity.CRITICAL,
                    now,
                )
            )
            continue
        actual_con_id = int(broker_order["contract"]["conId"])
        actual_side = str(broker_order["action"])
        actual_quantity = float(
            broker_order.get("remaining_quantity", broker_order["quantity"])
        )
        for field, wanted_value, actual_value in (
            ("con_id", expected_order.con_id, actual_con_id),
            ("side", expected_order.side, actual_side),
            ("quantity", expected_order.quantity, actual_quantity),
            *(
                (
                    field,
                    wanted,
                    broker_order.get(
                        "quantity" if field == "total_quantity" else field
                    ),
                )
                for field, wanted in expected_order.terms.items()
            ),
        ):
            if not same_order_term(field, wanted_value, actual_value):
                differences.append(
                    _difference(
                        "order",
                        field,
                        reference,
                        wanted_value,
                        actual_value,
                        0,
                        ReconciliationSeverity.CRITICAL,
                        now,
                    )
                )

    actual_execution_ids = {str(row["exec_id"]) for row in snapshot["executions"]}
    for execution_id in sorted(expected.execution_ids - actual_execution_ids):
        differences.append(
            _difference(
                "execution",
                "exec_id",
                execution_id,
                "present",
                "missing_from_gateway_window",
                0,
                ReconciliationSeverity.WARNING,
                now,
            )
        )

    if cash_warning is not None:
        raise ValueError("人工差额豁免已下线，必须用券商实际流水对账")

    for currency, expected_cash in expected.cash_by_currency.items():
        key = f"$LEDGER-CashBalance:{currency}"
        raw_cash = snapshot.get("account_values", {}).get(key)
        actual_cash = float(raw_cash) if raw_cash is not None else None
        tolerance = max(
            cash_absolute_tolerance, abs(expected_cash) * cash_relative_tolerance
        )
        if actual_cash is None or abs(actual_cash - expected_cash) > tolerance:
            difference = _difference(
                "cash",
                "cash_balance",
                currency,
                expected_cash,
                actual_cash,
                tolerance,
                ReconciliationSeverity.CRITICAL,
                now,
            )
            differences.append(difference)

    account = snapshot["account"]
    money_fields: tuple[tuple[Literal["cash", "equity"], str, float | None], ...] = (
        ("equity", "equity", expected.equity),
        ("cash", "available_funds", expected.available_funds),
    )
    for category, field, expected_amount in money_fields:
        if expected_amount is None:
            continue
        broker_amount = float(account[field])
        tolerance = max(
            cash_absolute_tolerance,
            abs(expected_amount) * cash_relative_tolerance,
        )
        if abs(broker_amount - expected_amount) > tolerance:
            differences.append(
                _difference(
                    category,
                    field,
                    "account",
                    expected_amount,
                    broker_amount,
                    tolerance,
                    ReconciliationSeverity.WARNING,
                    now,
                )
            )

    status: Literal["reconciled", "warning", "degraded"] = "reconciled"
    if any(row.severity is ReconciliationSeverity.CRITICAL for row in differences):
        status = "degraded"
    elif differences:
        status = "warning"
    return BrokerReconciliationReport(
        account_digest=str(snapshot["account_digest"]),
        observed_at=now,
        status=status,
        differences=differences,
        broker_positions=broker_positions,
        expected_positions=expected.positions,
        broker_active_order_refs=sorted(broker_orders),
        expected_active_order_refs=sorted(expected_orders),
    )
