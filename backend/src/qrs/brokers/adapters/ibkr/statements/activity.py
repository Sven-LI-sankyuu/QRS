"""把单账户实际日报包提取为十进制财务事实，精确验账并核对重复日期。"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date
from decimal import Decimal
from xml.etree.ElementTree import Element

from .cash import (
    cash_balances,
    currency_code,
    money,
    report_date,
    verify_cash_movements,
)
from .envelope import _statement_identity, report_statements
from .models import AccountActivity, ActivityPeriod, NetAsset
from .records import fills, movements, positions

UNSUPPORTED_ASSETS = (
    "bonds",
    "options",
    "funds",
    "commodities",
    "notes",
    "crypto",
    "softDollars",
    "cfdUnrealizedPl",
    "forexCfdUnrealizedPl",
    "ipoSubscription",
    "physDel",
    "slbCashCollateral",
    "slbDirectSecuritiesBorrowed",
    "slbDirectSecuritiesLent",
    "cgtWithholdingAccruals",
    "eventContractInterestAccruals",
    "incentiveCouponAccruals",
    "liteSurchargeAccruals",
    "marginFinancingChargeAccruals",
    "providerCryptoCash",
)


def _period(statement: Element, currency: str, ref: str) -> ActivityPeriod:
    """核验一份真实期间报表，净值与期末持仓、现金分项必须一致。"""
    for name in (
        "OpenPositions",
        "Trades",
        "CashTransactions",
        "CashReport",
        "EquitySummaryInBase",
        "ChangeInNAV",
    ):
        if len(statement.findall(name)) > 1:
            raise ValueError(f"报表分区重复：{name}")
    identity = _statement_identity(statement)
    start, end = (report_date(identity[key]) for key in ("fromDate", "toDate"))
    holdings = positions(statement, end, ref)
    transactions = fills(statement, ref)
    cash = cash_balances(statement, currency, ref)
    cash_activity = movements(statement, ref)
    verify_cash_movements(cash_activity, cash)
    navs, seen = [], set()
    for index, row in enumerate(
        statement.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")
    ):
        if row.get("currency") != currency or row.get("model", ""):
            raise ValueError("净资产包含其他币种或模型")
        day = report_date(row.get("reportDate", ""))
        if day > end or day in seen:
            raise ValueError("净资产日期重复或超过报告结束日")
        seen.add(day)
        for key in UNSUPPORTED_ASSETS:
            if key in row.attrib and money(row, key) != 0:
                raise ValueError(f"尚未支持的净资产分项：{key}")
        total = money(row, "total")
        components = [
            money(row, key)
            for key in ("cash", "stock", "dividendAccruals", "interestAccruals")
        ]
        if sum(components, Decimal(0)) != total:
            raise ValueError("净资产分项未对平")
        navs.append(
            NetAsset(
                day,
                total,
                *components,
                holdings if day == end else None,
                f"{ref}/EquitySummaryInBase/{index}",
            )
        )
    closing = next((nav for nav in navs if nav.day == end), None)
    if closing is None:
        raise ValueError("报表缺少结束日净资产")
    if (
        holdings is not None
        and sum(
            (position.value * position.fx_rate for position in holdings), Decimal(0)
        )
        != closing.stock
    ):
        raise ValueError("持仓市值与净资产股票分项不一致")
    base = next(balance for balance in cash if balance.currency == "BASE_SUMMARY")
    if base.ending != closing.cash:
        raise ValueError("基础币现金汇总与净资产现金分项不一致")
    information = statement.find("AccountInformation")
    assert information is not None
    change = statement.find("ChangeInNAV")
    opening, external, twr, has_external = None, None, None, None
    if change is not None:
        if change.get("currency") != currency or any(
            change.get(key) != statement.get(key) for key in ("fromDate", "toDate")
        ):
            raise ValueError("收益率分区的币种或期间与报表不符")
        opening = money(change, "startingValue")
        if money(change, "endingValue") != closing.total:
            raise ValueError("收益率分区期末净资产与账户不符")
        earlier = [nav for nav in navs if nav.day < start]
        if earlier and max(earlier, key=lambda nav: nav.day).total != opening:
            raise ValueError("收益率分区期初净资产与账户不符")
        twr = money(change, "twr") if change.get("twr") not in {None, ""} else None
        if twr is not None and twr < -100:
            raise ValueError("官方时间加权收益率低于负百分之百")
        if cash_activity is not None and "depositsWithdrawals" in change.attrib:
            external = sum(
                (
                    money(change, key)
                    for key in (
                        "depositsWithdrawals",
                        "internalCashTransfers",
                        "assetTransfers",
                        "linkingAdjustments",
                    )
                    if key in change.attrib
                ),
                Decimal(0),
            )
            has_external = (
                any(
                    row.kind == "Deposits/Withdrawals" and row.amount != 0
                    for row in cash_activity
                )
                or external != 0
            )
            deposits = sum(
                (
                    row.amount * row.fx_rate
                    for row in cash_activity
                    if row.kind == "Deposits/Withdrawals"
                ),
                Decimal(0),
            )
            if (
                "depositsWithdrawals" in change.attrib
                and money(change, "depositsWithdrawals") != deposits
            ):
                raise ValueError("收益率分区入出金与逐笔原币明细不符")
            if any(
                money(change, key) != 0
                for key in (
                    "paxosTransfers",
                    "excessFundSweep",
                    "carbonCredits",
                    "donations",
                )
                if key in change.attrib
            ):
                external = None
                has_external = True
    return ActivityPeriod(
        start,
        end,
        identity["whenGenerated"],
        tuple(sorted(navs, key=lambda nav: nav.day)),
        cash,
        cash_activity,
        transactions,
        information.get("recurringTransactions", ""),
        opening,
        external,
        twr,
        has_external,
    )


def merge_net_assets(periods: tuple[ActivityPeriod, ...]) -> tuple[NetAsset, ...]:
    """核对重复日全部净资产分项，完整持仓可以补充未知持仓。"""
    selected: dict[date, NetAsset] = {}
    for period in periods:
        for nav in period.net_assets:
            old = selected.get(nav.day)
            if old is not None:
                if replace(old, positions=None, source_ref="") != replace(
                    nav, positions=None, source_ref=""
                ):
                    raise ValueError("同日净资产分项在报表间冲突")
                if old.positions is not None:
                    if nav.positions is not None:
                        previous = [
                            replace(row, source_ref="") for row in old.positions
                        ]
                        current = [replace(row, source_ref="") for row in nav.positions]
                        if previous != current:
                            raise ValueError("同日完整持仓在报表间冲突")
                    continue
            selected[nav.day] = nav
    return tuple(selected[day] for day in sorted(selected))


def parse_activity(raw: bytes, expected_account_digest: str) -> AccountActivity:
    """纯解析单账户原文，拒绝不一致身份、财务差额与重复日修订。"""
    statements = report_statements(raw, expected_account_digest)
    digest = hashlib.sha256(raw).hexdigest()
    identity = None
    periods = []
    for index, statement in enumerate(statements):
        information = statement.find("AccountInformation")
        if (
            information is None
            or len(statement.findall("AccountInformation")) != 1
            or information.get("model", "")
        ):
            raise ValueError("报表缺少单账户基础信息")
        account = statement.get("accountId", "")
        if not account.startswith(("DU", "U")):
            raise ValueError("账户环境无法核实")
        current = (
            "paper" if account.startswith("DU") else "live",
            currency_code(information.get("currency", "")),
            report_date(information.get("dateOpened", ""))
            if information.get("dateOpened")
            else None,
        )
        if identity is not None and identity != current:
            raise ValueError("同账户报表环境、币种或开户日冲突")
        identity = current
        periods.append(_period(statement, current[1], f"{digest}/{index}"))
    assert identity is not None
    result = AccountActivity(expected_account_digest, *identity, digest, tuple(periods))
    merge_net_assets(result.periods)
    _cash_continuity(result.periods)
    return result


def combine_activities(activities: tuple[AccountActivity, ...]) -> AccountActivity:
    """合并同账户已验账原件，重叠期间只允许完全相同的财务事实。"""
    if not activities:
        raise ValueError("没有已选择的账户报表")
    first = activities[0]
    selected: dict[tuple[date, date], ActivityPeriod] = {}
    for activity in activities:
        if (
            activity.account_digest,
            activity.environment,
            activity.currency,
            activity.opened,
        ) != (first.account_digest, first.environment, first.currency, first.opened):
            raise ValueError("所选报表的账户身份不一致")
        for period in activity.periods:
            key = period.start, period.end
            old = selected.get(key)
            if old is not None:
                if replace(_financial_period(old), cash=()) != replace(
                    _financial_period(period), cash=()
                ):
                    raise ValueError("同日报表现金、持仓或成交发生修订冲突")
                balances = {row.currency: row for row in old.cash}
                for row in period.cash:
                    previous = balances.get(row.currency)
                    if previous is not None and replace(
                        previous, source_ref=""
                    ) != replace(row, source_ref=""):
                        raise ValueError("同日报表原币现金发生修订冲突")
                previous_currencies = set(balances)
                current_currencies = {row.currency for row in period.cash}
                if previous_currencies < current_currencies:
                    selected[key] = period
                elif not current_currencies <= previous_currencies:
                    raise ValueError("同日报表原币分区无法由一份完整原件覆盖")
            else:
                selected[key] = period
    periods = tuple(selected[key] for key in sorted(selected))
    if any(
        left.end >= right.start
        for left, right in zip(periods, periods[1:], strict=False)
    ):
        raise ValueError("所选报表存在无法归并的重叠期间")
    merge_net_assets(periods)
    _cash_continuity(periods)
    return replace(
        first,
        raw_sha256="" if len(activities) > 1 else first.raw_sha256,
        periods=periods,
    )


def _cash_continuity(periods: tuple[ActivityPeriod, ...]) -> None:
    """前一期净值明确连续时，核对两份报表共有原币的期末与期初。"""
    for previous, current in zip(periods, periods[1:], strict=False):
        if previous.end not in {nav.day for nav in current.net_assets}:
            continue
        ending = {row.currency: row.ending for row in previous.cash}
        for row in current.cash:
            if (
                row.currency != "BASE_SUMMARY"
                and row.currency in ending
                and ending[row.currency] != row.starting
            ):
                raise ValueError("相邻报告日原币现金余额不连续")


def _financial_period(period: ActivityPeriod) -> ActivityPeriod:
    """比较财务内容时只移除原件定位与生成时刻，未知分区保持未知。"""
    navs = tuple(
        replace(
            nav,
            source_ref="",
            positions=tuple(replace(row, source_ref="") for row in nav.positions)
            if nav.positions is not None
            else None,
        )
        for nav in period.net_assets
    )
    return replace(
        period,
        generated_raw="",
        net_assets=navs,
        cash=tuple(replace(row, source_ref="") for row in period.cash),
        movements=tuple(replace(row, source_ref="") for row in period.movements)
        if period.movements is not None
        else None,
        fills=tuple(replace(row, source_ref="") for row in period.fills)
        if period.fills is not None
        else None,
    )
