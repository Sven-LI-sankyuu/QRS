"""提取报表中的真实持仓、成交与现金活动，保留原始日期及来源定位。"""

from __future__ import annotations

from datetime import date
from xml.etree.ElementTree import Element

from .cash import currency_code, money, report_date
from .models import BrokerFill, CashMovement, Position


def positions(
    statement: Element, ending: date, ref: str
) -> tuple[Position, ...] | None:
    """读取股票汇总持仓；缺失分区保持未知，不解释为空仓。"""
    section = statement.find("OpenPositions")
    if section is None:
        return None
    result, seen = [], set()
    for index, row in enumerate(section):
        if row.tag != "OpenPosition" or row.get("levelOfDetail") != "SUMMARY":
            raise ValueError("账户持仓要求 SUMMARY，禁止混入逐批次行")
        if row.get("assetCategory") != "STK" or row.get("model", ""):
            raise ValueError("报表提取尚未支持该持仓资产或模型")
        con_id = int(row.get("conid", "0"))
        symbol = row.get("symbol", "")
        if (
            con_id <= 0
            or con_id in seen
            or not symbol
            or report_date(row.get("reportDate", "")) != ending
        ):
            raise ValueError("持仓身份重复、缺失或日期不符")
        seen.add(con_id)
        result.append(
            Position(
                con_id,
                symbol,
                currency_code(row.get("currency", "")),
                money(row, "position"),
                money(row, "costBasisPrice"),
                money(row, "markPrice"),
                money(row, "positionValue"),
                money(row, "fxRateToBase"),
                money(row, "fifoPnlUnrealized"),
                f"{ref}/OpenPositions/{index}",
            )
        )
    return tuple(sorted(result, key=lambda item: item.con_id))


def fills(statement: Element, ref: str) -> tuple[BrokerFill, ...] | None:
    """只提取逐笔成交，不制造订单或执行编号，也不忽略未支持行。"""
    section = statement.find("Trades")
    if section is None:
        return None
    result = []
    for index, row in enumerate(section):
        if row.tag != "Trade" or row.get("levelOfDetail") != "EXECUTION":
            raise ValueError("账户成交要求 EXECUTION，禁止混入汇总或未知行")
        if row.get("assetCategory") not in {"STK", "CASH"} or row.get("model", ""):
            raise ValueError("报表提取尚未支持该成交资产或模型")
        side, symbol = row.get("buySell", ""), row.get("symbol", "")
        if side not in {"BUY", "SELL"} or not symbol:
            raise ValueError("成交方向或标的缺失")
        fx_rate = money(row, "fxRateToBase") if row.get("fxRateToBase") else None
        if fx_rate is not None and fx_rate <= 0:
            raise ValueError("官方成交基币换算汇率必须为正数")
        result.append(
            BrokerFill(
                report_date(row.get("tradeDate", "")),
                row.get("assetCategory", ""),
                int(row.get("conid", "0")),
                symbol,
                side,
                money(row, "quantity"),
                money(row, "tradePrice"),
                currency_code(row.get("currency", "")),
                money(row, "ibCommission"),
                currency_code(row.get("ibCommissionCurrency", "")),
                money(row, "proceeds"),
                money(row, "fifoPnlRealized"),
                row.get("dateTime", ""),
                row.get("tradeID", ""),
                row.get("ibExecID", ""),
                f"{ref}/Trades/{index}",
                fx_rate,
                tuple(
                    f"{key}={row.get(key)}"
                    for key in (
                        "origTradeID",
                        "origOrderID",
                        "origTradeDate",
                        "origTradePrice",
                        "changeInPrice",
                        "changeInQuantity",
                        "cancelled",
                        "correction",
                        "transactionType",
                        "notes",
                    )
                    if row.get(key)
                    and (
                        row.get(key)
                        not in {"ExchTrade", "Trade", "N", "false", "0", "0.0", "0.00"}
                        if key != "notes"
                        else bool({"Ca", "Co"} & set(row.get(key).split(";")))
                    )
                ),
            )
        )
    return tuple(result)


def movements(statement: Element, ref: str) -> tuple[CashMovement, ...] | None:
    """读取全部现金活动类型，业务收入和外部入出金的归属留给消费者。"""
    section = statement.find("CashTransactions")
    if section is None:
        return None
    result, seen = [], set()
    for index, row in enumerate(section):
        if row.tag != "CashTransaction" or row.get("model", ""):
            raise ValueError("现金活动含未支持的行或模型")
        if row.get("levelOfDetail") != "DETAIL" or not row.get("type"):
            raise ValueError("现金活动要求明确的 DETAIL 类型")
        transaction = row.get("transactionID", "")
        if transaction and transaction in seen:
            raise ValueError("现金活动交易编号重复")
        seen.add(transaction)
        result.append(
            CashMovement(
                report_date(row.get("reportDate", "")),
                row.get("type", ""),
                row.get("symbol", ""),
                currency_code(row.get("currency", "")),
                money(row, "amount"),
                money(row, "fxRateToBase"),
                row.get("dateTime", ""),
                row.get("transactionID", ""),
                f"{ref}/CashTransactions/{index}",
            )
        )
    return tuple(result)
