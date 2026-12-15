"""东方财富历史请求和身份校验。调用方分别负责归档或短期展示。"""

from datetime import timedelta


def request_klines(session, secid, klt, adjustment, start, end, **kwargs):
    """按交易所代码及半开日期范围请求原始 K 线。"""
    params = {
        "secid": secid,
        "klt": klt,
        "fqt": adjustment,
        "beg": start.strftime("%Y%m%d"),
        "end": (end - timedelta(days=1)).strftime("%Y%m%d"),
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
    }
    return session.get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get", params=params, **kwargs
    )


def kline_rows(payload, secid):
    """检查市场和代码，不允许用同名证券代替。"""
    market, code = secid.split(".")
    data = payload.get("data")
    if (
        payload.get("rc") != 0
        or not data
        or str(data["code"]) != code
        or int(data["market"]) != int(market)
    ):
        raise ValueError(f"东方财富证券身份不一致或无数据：{secid}")
    return [line.split(",") for line in data["klines"]]
