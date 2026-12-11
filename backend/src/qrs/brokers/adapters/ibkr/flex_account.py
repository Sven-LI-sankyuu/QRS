"""把已验账的报表财务事实适配到 QRS 观察格式及通用报告表格。

纯解析由 statements 包负责；本层集中处理日频索引、持仓权重、API 数值与表格，
不获取报表、不写账户历史，也不修改执行权限。
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from .statements import AccountActivity, merge_net_assets, parse_activity
from .statements.models import NetAsset


@lru_cache(maxsize=4096)
def close_at(day: str, calendar: str) -> str:
    """提供日频历史索引；保留报告日期和精度，不声称这是实际成交时刻。"""
    exchange = xcals.get_calendar(calendar)
    if exchange.is_session(day):
        closed = exchange.session_close(day)
        if exchange.minute_to_session(
            closed.floor("min"), direction="previous"
        ) != pd.Timestamp(day):
            closed -= timedelta(microseconds=1)
        return closed.isoformat()
    return (
        datetime.combine(
            datetime.fromisoformat(day).date(), time.max, ZoneInfo(str(exchange.tz))
        )
        .astimezone(UTC)
        .isoformat()
    )


def _position_rows(nav: NetAsset, at: str) -> list[dict[str, Any]]:
    """适配现有仓位合同，策略归属保持未知，权重使用整账户净值。"""
    return [
        dict(
            con_id=row.con_id,
            sec_type="STK",
            symbol=row.symbol,
            currency=row.currency,
            quantity=float(row.quantity),
            strategy_quantity=None,
            ownership="unknown",
            average_cost=float(row.cost_price),
            price=float(row.mark_price),
            price_at=at,
            market_value=float(row.value),
            market_value_base=float(row.value * row.fx_rate),
            weight_percent=float(row.value * row.fx_rate / nav.total * 100)
            if nav.total
            else None,
            unrealized_pnl=float(row.unrealized_pnl * row.fx_rate),
            valuation_reason=None,
        )
        for row in nav.positions or ()
    ]


def _tables(activity: AccountActivity) -> tuple[list[dict[str, Any]], int]:
    """把完整财务历史映射成通用表格，只输出财务白名单字段。"""
    cash, movements, fills, holdings, schedules = [], [], [], [], []
    for period in activity.periods:
        day = period.end.isoformat()
        for row in period.cash:
            changes = dict(row.changes)
            cash.append(
                [
                    day,
                    f"基币汇总（{activity.currency}）"
                    if row.currency == "BASE_SUMMARY"
                    else row.currency,
                    str(row.starting),
                    str(row.ending),
                    str(changes["dividends"]) if "dividends" in changes else "—",
                    str(changes["brokerInterest"])
                    if "brokerInterest" in changes
                    else "—",
                    str(changes["depositWithdrawals"])
                    if "depositWithdrawals" in changes
                    else "—",
                ]
            )
        for row in period.movements or ():
            movements.append(
                [
                    row.day.isoformat(),
                    row.kind,
                    row.symbol,
                    row.currency,
                    str(row.amount),
                    row.raw_time,
                ]
            )
        for row in period.fills or ():
            fills.append(
                [
                    row.day.isoformat(),
                    row.symbol,
                    row.side,
                    str(row.quantity),
                    str(row.price),
                    row.currency,
                    str(row.commission),
                    row.commission_currency,
                    row.raw_time,
                ]
            )
        for nav in period.net_assets:
            for row in nav.positions or ():
                holdings.append(
                    [
                        nav.day.isoformat(),
                        row.symbol,
                        str(row.quantity),
                        row.currency,
                        str(row.value),
                        str(row.value * row.fx_rate),
                        str(row.unrealized_pnl * row.fx_rate),
                    ]
                )
        for raw in filter(None, period.recurring_raw.split(";")):
            cells = raw.split("~")
            if len(cells) != 8:
                raise ValueError("周期交易登记格式尚未支持")
            if cells[1:] not in schedules:
                schedules.append(cells[1:])
    tables = [
        dict(
            title="现金汇总",
            columns=["报告日", "币种", "期初", "期末", "股息", "券商利息", "入出金"],
            rows=cash,
        ),
        dict(
            title="现金活动",
            columns=["报告日", "类型", "标的", "币种", "金额", "来源原始时刻"],
            rows=movements,
        ),
        dict(
            title="券商成交",
            columns=[
                "交易日",
                "标的",
                "方向",
                "数量",
                "成交价",
                "币种",
                "佣金",
                "费用币种",
                "来源原始时刻",
            ],
            rows=fills,
        ),
        dict(
            title="持仓历史",
            columns=[
                "报告日",
                "标的",
                "数量",
                "币种",
                "市值",
                f"市值（{activity.currency}）",
                f"未实现盈亏（{activity.currency}）",
            ],
            rows=holdings,
        ),
    ]
    if schedules:
        tables.append(
            dict(
                title="周期交易登记",
                columns=[
                    "类型",
                    "金额口径",
                    "频率",
                    "开始日",
                    "结束日",
                    "币种",
                    "金额",
                ],
                rows=schedules,
            )
        )
    return tables, len(schedules)


def adapt_activity(activity: AccountActivity, calendar: str = "XNYS") -> dict[str, Any]:
    """将纯解析结果映射为既有只读观察合同，保留财务日期与未知信息。"""
    for period in activity.periods:
        if period.fills is None or period.movements is None:
            raise ValueError("报表缺少成交或现金活动分区，不能发布完整账户观察")
        if (
            next(nav for nav in period.net_assets if nav.day == period.end).positions
            is None
        ):
            raise ValueError("报表缺少期末持仓分区，不能发布完整账户观察")
    snapshots = []
    periods = {period.end: period for period in activity.periods}
    for nav in merge_net_assets(activity.periods):
        day = nav.day.isoformat()
        at = close_at(day, calendar)
        period = periods.get(nav.day)
        cash = (
            {
                balance.currency: float(balance.ending)
                for balance in period.cash
                if balance.currency != "BASE_SUMMARY"
            }
            if period
            else {}
        )
        snapshots.append(
            dict(
                at=at,
                account=dict(
                    equity=float(nav.total),
                    equity_decimal=str(nav.total),
                    currency=activity.currency,
                    as_of=at,
                    cash_by_currency=cash,
                    positions_complete=nav.positions is not None,
                    observation_source="statement",
                    report_date=day,
                    as_of_precision="session"
                    if xcals.get_calendar(calendar).is_session(day)
                    else "report_day",
                ),
                positions=_position_rows(nav, at),
                source_digest=nav.source_ref.split("/")[0],
                statement_sha256=nav.source_ref.split("/")[0],
                source_ref=nav.source_ref,
            )
        )
    tables, recurring = _tables(activity)
    checks = []
    for period in activity.periods:
        for balance in period.cash:
            change = sum((value for _, value in balance.changes), Decimal(0))
            proof = {}
            if balance.detailed_commission is not None:
                reported = dict(balance.changes)["commissions"]
                change += balance.detailed_commission - reported
                proof = dict(
                    reported_commission=str(reported),
                    detailed_commission=str(balance.detailed_commission),
                )
            if balance.rounding_terms:
                proof.update(
                    rounding_residual=str(balance.rounding_residual),
                    rounding_mode="half_even",
                    rounding_terms={
                        key: str(quantum) for key, quantum in balance.rounding_terms
                    },
                )
            checks.append(
                dict(
                    report_date=period.end.isoformat(),
                    currency=balance.currency,
                    starting=str(balance.starting),
                    change=str(change),
                    ending=str(balance.ending),
                    source_ref=balance.source_ref,
                    **proof,
                )
            )
    return dict(
        account_digest=activity.account_digest,
        environment=activity.environment,
        currency=activity.currency,
        statement_sha256=activity.raw_sha256,
        fromDate=min(period.start for period in activity.periods).strftime("%Y%m%d"),
        toDate=max(period.end for period in activity.periods).strftime("%Y%m%d"),
        whenGenerated=max(period.generated_raw for period in activity.periods),
        opened_at=activity.opened.isoformat() if activity.opened else None,
        snapshots=snapshots,
        tables=tables,
        cash_audit=checks,
        recurring_count=recurring,
        statement_count=len(activity.periods),
        report_dates=[period.end.isoformat() for period in activity.periods],
        available_funds=None,
    )


def account_statement(raw: bytes, account_digest: str, calendar: str = "XNYS") -> dict:
    """将经过十进制验账的活动报表转换为只读账户观察。"""
    return adapt_activity(parse_activity(raw, account_digest), calendar)


def cash_flow_evidence(
    activity: AccountActivity, start: datetime, end: datetime, timezone: str
) -> dict[str, Any]:
    """以完整官方期间及逐笔现金活动证明无外部资金流，净额为零不能替代逐笔核验。"""
    if start.tzinfo is None or end.tzinfo is None or end < start:
        raise ValueError("资金流核验期间必须有效且带时区")
    first = start.astimezone(ZoneInfo(timezone)).date()
    last = end.astimezone(ZoneInfo(timezone)).date()
    cursor = first
    result = dict(
        verified=False,
        source="ibkr_flex",
        reason="官方报表未完整覆盖观察期",
        start=first.isoformat(),
        end=last.isoformat(),
        source_sha256=activity.raw_sha256,
        official_through=max(
            (period.end.isoformat() for period in activity.periods), default=None
        ),
        verified_through=None,
    )
    unclassified_transfers = {
        "accountTransfers",
        "internalTransfers",
        "linkingAdjustments",
        "paxosTransfers",
        "excessFundSweep",
        "debitCardActivity",
        "billPay",
    }
    relevant = [
        period
        for period in activity.periods
        if period.end >= first and period.start <= last
    ]
    if any(
        row.kind == "Deposits/Withdrawals"
        and row.amount != 0
        and first <= row.day <= last
        for period in relevant
        for row in period.movements or ()
    ):
        return {**result, "reason": "观察期存在官方确认的外部入出金"}
    for period in sorted(activity.periods, key=lambda item: item.start):
        if period.end < first or period.start > last:
            continue
        if period.start > cursor:
            return result
        if period.movements is None:
            return {**result, "reason": "官方报表缺少 CashTransactions 现金活动分区"}
        if any(
            field in unclassified_transfers and amount != 0
            for balance in period.cash
            for field, amount in balance.changes
        ):
            return {**result, "reason": "官方现金汇总含尚未定位期间的转账项目"}
        cursor = max(cursor, period.end + timedelta(days=1))
        result["verified_through"] = min(period.end, last).isoformat()
    return (
        {
            **result,
            "verified": True,
            "reason": "官方报表完整覆盖，逐笔确认无外部资金进出",
        }
        if cursor > last
        else result
    )


def statement_executions(activity):
    """解释 Flex 的原生资产类别、方向和费用，返回基币名义金额及身份。"""
    from qrs.brokers.accounts.statement_facts import StatementExecution

    rows = []
    for period in activity.periods:
        for fill in period.fills or ():
            rate = (
                Decimal(1)
                if fill.currency == activity.currency
                else fill.fx_rate_to_base
            )
            notional = (
                abs(fill.quantity) * fill.price * rate
                if rate is not None and fill.asset_category in {"STK", "CASH"}
                else None
            )
            side = {"BUY": "buy", "SELL": "sell", "BOT": "buy", "SLD": "sell"}.get(
                fill.side.upper()
            )
            if side is None:
                raise ValueError("未知报表成交方向")
            rows.append(
                StatementExecution(
                    day=fill.day,
                    execution_id=fill.execution_id,
                    instrument=fill.symbol,
                    native_contract=str(fill.con_id),
                    side=side,
                    price=fill.price,
                    quantity=abs(fill.quantity),
                    currency=fill.currency,
                    notional_base=notional,
                    commission=-fill.commission,
                    fee_currency=fill.commission_currency,
                    source_ref=fill.source_ref,
                )
            )
    return rows


def normalized_execution_event(event):
    """读取已存的 Flex 或网关历史事件，保留原编号并提供同一经济成交身份。"""
    if event.get("kind") not in {"execution", "fee"}:
        return event
    identity = event["exec_id"]
    if event.get("source") == "broker_statement":
        identity = identity.removeprefix("ibkr-execution:")
    return {
        **event,
        "canonical_execution_id": identity,
        "native_contract": str(event["con_id"])
        if event.get("con_id") is not None
        else None,
    }


def activity_return_periods(activity, sources, calendar="XNYS"):
    """将官方收益区间转换为账户公共合同，保留实际可知时间及来源。"""
    from datetime import datetime

    from qrs.brokers.accounts.returns import AccountReturnPeriod

    received = {
        source["sha256"]: datetime.fromisoformat(source["received_at"])
        for source in sources
    }
    result = []
    for period in activity.periods:
        earlier = [nav for nav in period.net_assets if nav.day < period.start]
        if not earlier or period.opening_equity is None:
            continue
        opening = max(earlier, key=lambda nav: nav.day)
        closing = next(nav for nav in period.net_assets if nav.day == period.end)
        result.append(
            AccountReturnPeriod(
                start_at=datetime.fromisoformat(
                    close_at(opening.day.isoformat(), calendar)
                ),
                end_at=datetime.fromisoformat(
                    close_at(closing.day.isoformat(), calendar)
                ),
                opening_equity=period.opening_equity,
                closing_equity=closing.total,
                return_percent=period.time_weighted_return,
                external_flow=period.external_flow_base,
                observed_at=received[closing.source_ref.split("/")[0]],
                currency=activity.currency,
                source_ref="/".join(closing.source_ref.split("/")[:2]) + "/ChangeInNAV",
                has_external_flows=period.has_external_flows,
            )
        )
    return result


def audit_snapshot(
    raw: bytes, snapshot: dict, account_digest: str, calendar: str
) -> dict:
    """仅对齐期末同一时点，按账户币种、合约号和原币现金逐项对账。"""
    activity = parse_activity(raw, account_digest)
    closing = max(activity.periods, key=lambda period: period.end)
    nav = next(row for row in closing.net_assets if row.day == closing.end)
    as_of = close_at(closing.end.isoformat(), calendar)
    if (
        snapshot["schema_version"],
        snapshot["account_digest"],
        snapshot["environment"],
        snapshot["account"]["currency"],
    ) != ("ibkr-snapshot-1.0", account_digest, activity.environment, activity.currency):
        raise ValueError("网关快照的格式、环境、账户或币种与报表不符")
    if datetime.fromisoformat(snapshot["completed_at"]) != datetime.fromisoformat(
        as_of
    ):
        raise ValueError("网关快照和报表没有相同的期末估值时点")
    cash = {
        row.currency: row.ending
        for row in closing.cash
        if row.currency != "BASE_SUMMARY"
    }
    if nav.positions is None or not cash:
        raise ValueError("官方期末持仓或原币现金缺少证据")
    expected = {"equity": nav.total}
    expected.update({"cash:" + currency: amount for currency, amount in cash.items()})
    expected.update(
        {"position:" + str(row.con_id): row.quantity for row in nav.positions}
    )
    observed = {"equity": Decimal(str(snapshot["account"]["equity"]))}
    prefix = "$LEDGER-CashBalance:"
    for name, amount in snapshot["account_values"].items():
        if name.startswith(prefix) and name.removeprefix(prefix) != "BASE":
            observed["cash:" + name.removeprefix(prefix)] = Decimal(str(amount))
    for row in snapshot["positions"]:
        key = "position:" + str(row["contract"]["conId"])
        if key in observed:
            raise ValueError("网关快照含重复合约")
        observed[key] = Decimal(str(row["quantity"]))
    differences = []
    for key in sorted(expected.keys() | observed.keys()):
        left, right = expected.get(key), observed.get(key)
        if left is None or right is None or left != right:
            differences.append(
                {
                    "field": key,
                    "statement": str(left) if left is not None else None,
                    "gateway": str(right) if right is not None else None,
                }
            )
    return {
        "status": "difference" if differences else "matched",
        "account_digest": account_digest,
        "statement_sha256": activity.raw_sha256,
        "as_of": as_of,
        "differences": differences,
    }
