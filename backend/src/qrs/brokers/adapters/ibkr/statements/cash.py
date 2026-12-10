"""读取十进制财务值并验证现金恒等式，保留来源汇总与明细精度证据。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from xml.etree.ElementTree import Element

from .models import CashBalance, CashMovement

CASH_FLOWS = (
    "clientFees",
    "commissions",
    "commissionCreditsRedemption",
    "billableCommissions",
    "depositWithdrawals",
    "carbonCredits",
    "donations",
    "accountTransfers",
    "linkingAdjustments",
    "internalTransfers",
    "paxosTransfers",
    "excessFundSweep",
    "debitCardActivity",
    "billPay",
    "dividends",
    "insuredDepositInterest",
    "brokerInterest",
    "brokerFees",
    "bondInterest",
    "cashSettlingMtm",
    "realizedVm",
    "realizedForexVm",
    "cfdCharges",
    "netTradesSales",
    "netTradesPurchases",
    "advisorFees",
    "feesReceivables",
    "paymentInLieu",
    "transactionTax",
    "taxReceivables",
    "withholdingTax",
    "withholding871m",
    "withholdingCollectedTax",
    "salesTax",
    "billableSalesTax",
    "ipoSubscription",
    "fxTranslationGainLoss",
    "otherFees",
    "otherIncome",
    "other",
)

CASH_DETAIL = {
    "startingCash",
    "endingCash",
    "endingSettledCash",
    "deposits",
    "withdrawals",
    "slbEndingCashCollateral",
    "slbNetCash",
    "slbNetSecuritiesLentActivity",
    "slbNetSettledCash",
    "slbStartingCashCollateral",
    "referralFee",
}
CASH_IDENTITY = {
    "accountId",
    "acctAlias",
    "currency",
    "fromDate",
    "toDate",
    "levelOfDetail",
    "model",
}

CASH_ACTIVITY_FIELDS = {
    "Deposits/Withdrawals": "depositWithdrawals",
    "Broker Interest Paid": "brokerInterest",
    "Broker Interest Received": "brokerInterest",
    "Dividends": "dividends",
    "Payment In Lieu Of Dividends": "paymentInLieu",
    "Withholding Tax": "withholdingTax",
}


def money(row: Element, key: str) -> Decimal:
    """要求来源明确提供有限金额，缺失或无效数字直接失败。"""
    raw = row.get(key)
    if raw is None or raw == "":
        raise ValueError(f"报表缺少金额字段：{key}")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"报表金额无效：{key}") from None
    if not value.is_finite():
        raise ValueError(f"报表金额无效：{key}")
    return value


def report_date(raw: str) -> date:
    """读取八位日期，保留日精度。"""
    if len(raw) != 8 or not raw.isdigit():
        raise ValueError("报表日期必须为 yyyyMMdd")
    return datetime.strptime(raw, "%Y%m%d").date()


def currency_code(raw: str) -> str:
    """要求明确的三位大写币种。"""
    if len(raw) != 3 or not raw.isascii() or not raw.isalpha() or not raw.isupper():
        raise ValueError("报表币种无效")
    return raw


def _commission_detail(statement: Element, row: Element, base: str) -> Decimal | None:
    """只在逐笔佣金分别舍入后与汇总精确一致时提供完整明细精度。"""
    currency = base if row.get("currency") == "BASE_SUMMARY" else row.get("currency")
    trades = [
        item
        for item in statement.findall("./Trades/Trade")
        if item.get("assetCategory") != "CASH"
        and item.get("ibCommissionCurrency") == currency
    ]
    if not trades or any(item.get("levelOfDetail") != "EXECUTION" for item in trades):
        return None
    reported = money(row, "commissions")
    quantum = Decimal(1).scaleb(reported.as_tuple().exponent)
    amounts = [money(item, "ibCommission") for item in trades]
    rounded = sum(
        (amount.quantize(quantum, rounding=ROUND_HALF_UP) for amount in amounts),
        Decimal(0),
    )
    return sum(amounts, Decimal(0)) if rounded == reported else None


def _rounding_terms(
    starting: Decimal, ending: Decimal, changes: tuple[tuple[str, Decimal], ...]
) -> tuple[tuple[str, Decimal], ...]:
    """以来源小数位证明现金等式的舍入区间交集，拒绝固定金额容差。

    只处理现金余额已细于分、变动字段仅比余额少一位的格式。按券商 half-even
    规则计算每个字段的原像区间，临界端点由末位奇偶决定；原金额不作调整。
    """
    precision = min(starting.as_tuple().exponent, ending.as_tuple().exponent)
    if precision >= -2:
        return ()
    terms = tuple(
        (key, Decimal(1).scaleb(value.as_tuple().exponent))
        for key, value in changes
        if value and value.as_tuple().exponent == precision + 1
    )
    residual = ending - starting - sum((value for _, value in changes), Decimal(0))
    radius = sum((quantum / 2 for _, quantum in terms), Decimal(0))
    values = dict(changes)
    closed = all((values[key] / quantum) % 2 == 0 for key, quantum in terms)
    return (
        terms
        if abs(residual) < radius or abs(residual) == radius and closed and terms
        else ()
    )


def cash_balances(statement: Element, base: str, ref: str) -> tuple[CashBalance, ...]:
    """逐原币核验精确等式或来源舍入证明，保留全部原金额和证据。"""
    section = statement.find("CashReport")
    if section is None or not len(section):
        raise ValueError("报表没有现金汇总")
    result, seen = [], set()
    for index, row in enumerate(section):
        if row.tag != "CashReportCurrency":
            raise ValueError("现金汇总包含未支持的行类型")
        known = set(CASH_FLOWS) | CASH_DETAIL
        allowed = (
            CASH_IDENTITY
            | known
            | {key + suffix for key in known for suffix in ("Com", "Sec", "MTD", "YTD")}
        )
        if row.get("model", "") or set(row.attrib) - allowed:
            raise ValueError("现金汇总包含未支持的字段或模型")
        if any(row.get(key) != statement.get(key) for key in ("fromDate", "toDate")):
            raise ValueError("现金汇总期间与所属报表不一致")
        for key in CASH_DETAIL - {
            "startingCash",
            "endingCash",
            "endingSettledCash",
            "deposits",
            "withdrawals",
            "slbNetCash",
            "slbNetSettledCash",
        }:
            if key in row.attrib and money(row, key) != 0:
                raise ValueError(f"尚未支持的现金分项：{key}")
        currency = row.get("currency", "")
        if currency != "BASE_SUMMARY":
            currency_code(currency)
        if currency in seen:
            raise ValueError("现金币种重复")
        seen.add(currency)
        starting, ending = money(row, "startingCash"), money(row, "endingCash")
        changes = tuple(
            (key, money(row, key)) for key in CASH_FLOWS if key in row.attrib
        )
        change = sum((amount for _, amount in changes), Decimal(0))
        detailed = None
        if starting + change != ending and "commissions" in row.attrib:
            candidate = _commission_detail(statement, row, base)
            if candidate is not None:
                corrected = change - money(row, "commissions") + candidate
                if starting + corrected == ending:
                    detailed, change = candidate, corrected
        rounding = ()
        residual = Decimal(0)
        if starting + change != ending:
            rounding = _rounding_terms(starting, ending, changes)
            if not rounding:
                raise ValueError(f"报表现金汇总未对平：{currency}")
            residual = ending - starting - change
        result.append(
            CashBalance(
                currency,
                starting,
                ending,
                changes,
                detailed,
                f"{ref}/CashReport/{index}",
                residual,
                rounding,
            )
        )
    if "BASE_SUMMARY" not in seen:
        raise ValueError("现金汇总缺少基币汇总")
    return tuple(result)


def verify_cash_movements(
    movements: tuple[CashMovement, ...] | None,
    balances: tuple[CashBalance, ...],
) -> None:
    """逐原币核对已支持现金明细与分类汇总；缺失分区保持未知。"""
    if movements is None:
        return
    totals: dict[tuple[str, str], Decimal] = {}
    for movement in movements:
        field = CASH_ACTIVITY_FIELDS.get(movement.kind)
        if field is None:
            raise ValueError("现金活动类型尚未支持分类核验")
        key = movement.currency, field
        totals[key] = totals.get(key, Decimal(0)) + movement.amount
    for balance in balances:
        if balance.currency == "BASE_SUMMARY":
            continue
        changes = dict(balance.changes)
        for field in set(CASH_ACTIVITY_FIELDS.values()):
            if field not in changes:
                raise ValueError(f"现金汇总缺少明细核验分类：{field}")
            if changes[field] != totals.get((balance.currency, field), Decimal(0)):
                raise ValueError("现金活动明细与原币分类汇总不一致")
