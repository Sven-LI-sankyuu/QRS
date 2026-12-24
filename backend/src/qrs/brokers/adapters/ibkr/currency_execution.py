"""IBKR 现汇两腿与跨来源费用核对。只有真实执行编号才能形成兑换，交割目标不等于到账。"""

import re
from datetime import datetime
from decimal import Decimal

from qrs.brokers.contracts import BrokerStatementEntry


def currency_execution(*, pair, counter, quantity, rate, proceeds, **fields):
    """一条执行同时表达买入原币数量及有符号对价，避免归入股票成交或外部出入金。"""
    if (
        not re.fullmatch(r"[A-Z]{3}\.[A-Z]{3}", pair)
        or pair[4:] != counter
        or pair[:3] == counter
    ):
        raise ValueError("invalid_conversion_pair")
    if not quantity or rate <= 0 or quantity * rate != -proceeds:
        raise ValueError("invalid_conversion_legs")
    return BrokerStatementEntry(
        kind="conversion",
        currency=counter,
        symbol=pair,
        quantity=quantity,
        price=rate,
        cash_amount=proceeds,
        notional=abs(proceeds),
        **fields,
    )


def settlement_terms(db, entry, row, node, base):
    """绑定报表交割日与币种换算证据。同一执行不能更换目标或报表费用。"""
    date_text = node.get("settleDateTarget")
    target = datetime.strptime(date_text, "%Y%m%d").date() if date_text else None
    if target and target < row.day:
        raise ValueError("invalid_currency_settlement")
    db.execute("""CREATE TABLE IF NOT EXISTS ibkr_currency_terms
                  (execution TEXT PRIMARY KEY, target TEXT, counter TEXT,
                   base TEXT, rate TEXT, fee TEXT, fee_currency TEXT)""")
    fields = (
        target.isoformat() if target else None,
        entry.currency,
        base,
        str(row.fx_rate_to_base.normalize()) if row.fx_rate_to_base else None,
        str((-row.commission).normalize()),
        row.commission_currency,
    )
    prior = db.execute(
        "SELECT target,counter,base,rate,fee,fee_currency "
        "FROM ibkr_currency_terms WHERE execution=?",
        (entry.entry_id,),
    ).fetchone()
    if prior and tuple(prior) != fields:
        raise ValueError("conversion_terms_conflict")
    db.execute(
        "INSERT OR IGNORE INTO ibkr_currency_terms VALUES(?,?,?,?,?,?,?)",
        (entry.entry_id, *fields),
    )


def equivalent_fee(db, a, b, compare):
    """只用同一报表执行记录的对价币至基币汇率比较，非精确一致时保留冲突。"""
    if (
        a.kind != "fee"
        or b.kind != "fee"
        or not a.linked_entry_id
        or {a.source, b.source} != {"ibkr_gateway_commission", "ibkr_flex_commission"}
    ):
        return False
    if a.model_dump(
        exclude=compare | {"cash_amount", "currency", "commission"}
    ) != b.model_dump(exclude=compare | {"cash_amount", "currency", "commission"}):
        return False
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ibkr_currency_terms'"
    ).fetchone():
        return False
    terms = db.execute(
        "SELECT counter,base,rate,fee,fee_currency "
        "FROM ibkr_currency_terms WHERE execution=?",
        (a.linked_entry_id,),
    ).fetchone()
    if not terms or not terms[2]:
        return False
    counter, base, rate, fee, fee_currency = terms
    native, report = (a, b) if a.source == "ibkr_gateway_commission" else (b, a)
    return (
        counter == native.currency
        and base == report.currency == fee_currency
        and counter != base
        and native.commission is not None
        and native.cash_amount == -native.commission
        and report.commission
        == Decimal(fee)
        == -report.cash_amount
        == native.commission * Decimal(rate)
    )
