"""按上海交易日网格对齐上一个交易日的两融明细及相邻差分。

每个决策独立选择两份当时已知的报告，移出、未披露和缺前值均不前填。
"""

import pandas as pd

from qrs.data.instruments.calendar import calendar_for_range


def report_calendar(decisions):
    """给首个决策预留包含长假在内的前两场。"""
    first, last = min(decisions), max(decisions)
    return calendar_for_range("XSHG", pd.Timestamp(first) - pd.Timedelta(days=30), last)


def financing_history(frame, decisions, symbols):
    """对每个决策匹配前两场，保留未入选成员和两份记录实际可知时间。"""
    calendar = report_calendar(decisions)
    table = frame.loc[frame.symbol.isin(symbols)].copy()
    actual = table.timestamp.dt.tz_convert("Asia/Shanghai").dt.strftime("%Y-%m-%d")
    if not actual.eq(table.source_business_date).all():
        raise ValueError("两融报告业务日与本地记录日期不符")
    table["known"] = table.available_at
    if "reported_at" in table:
        reported = pd.to_datetime(table.reported_at, utc=True)
        table["known"] = table.known.where(table.known.ge(reported), reported)
    reports = {
        day: group.sort_values(["available_at"], kind="stable")
        for day, group in table.groupby("source_business_date")
    }
    outputs = []
    for day, cutoff in decisions.items():
        current = calendar.previous_session(day)
        prior = calendar.previous_session(current)
        result = pd.DataFrame(index=pd.Index(symbols, name="symbol"))
        for session, prefix in ((current, ""), (prior, "prior_")):
            business_date = session.date().isoformat()
            group = reports.get(business_date, table.iloc[:0])
            visible = (
                group.loc[group.known.le(cutoff)]
                .drop_duplicates("symbol", keep="last")
                .set_index("symbol")
            )
            if (
                "_qrs_eligibility" in visible
                and not visible._qrs_eligibility.eq("research").all()
            ):
                raise ValueError("两融明细可见发布的 research 资格不足")
            amounts = pd.to_numeric(visible.financing_balance, errors="raise")
            if ((amounts < 0) | (amounts == float("inf"))).any():
                raise ValueError("融资余额必须为有限非负金额")
            result[prefix + "margin_date"] = business_date
            result[prefix + "margin_available_at"] = visible.known
            result[prefix + "financing_balance"] = amounts
            if "financing_balance_resolution" in visible:
                result[prefix + "financing_balance_resolution"] = (
                    visible.financing_balance_resolution
                )
        result["financing_change"] = (
            result.financing_balance - result.prior_financing_balance
        )
        outputs.append(result.assign(date=day).reset_index())
    return (
        pd.concat(outputs, ignore_index=True).set_index(["date", "symbol"]).sort_index()
    )
