"""看盘身份与查询合同。只允许明确的市场和产品组合进入固定上游端点。"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class QuoteProtocolError(ValueError):
    """行情字段、时段或标的与请求不符。"""


SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
    "1w": 604800,
}
NAMES = {
    "BTCUSDT": "Bitcoin",
    "ETHUSDT": "Ethereum",
    "SOLUSDT": "Solana",
    "BNBUSDT": "BNB",
    "XRPUSDT": "XRP",
    "DOGEUSDT": "Dogecoin",
    "ADAUSDT": "Cardano",
    "SPY": "SPDR S&P 500 ETF",
    "QQQ": "Invesco QQQ",
    "AAPL": "Apple 苹果",
    "NVDA": "NVIDIA 英伟达",
    "TSLA": "Tesla 特斯拉",
    "MSFT": "Microsoft 微软",
    "GOOGL": "Alphabet 谷歌",
    "AMZN": "Amazon 亚马逊",
    "META": "Meta Platforms",
    "NFLX": "Netflix",
    "AMD": "Advanced Micro Devices",
    "^GSPC": "S&P 500 标普500",
    "^N225": "Nikkei 225 日经225",
    "^TNX": "US 10Y 美国十年期国债收益率",
    "^HSI": "Hang Seng 恒生指数",
    "^IXIC": "NASDAQ Composite 纳斯达克",
    "^DJI": "Dow Jones 道琼斯",
    "GC=F": "Gold 黄金",
    "CL=F": "WTI 原油",
    "SI=F": "Silver 白银",
    "ES=F": "E-mini S&P 500",
    "EURUSD=X": "EUR / USD 欧元",
    "GBPUSD=X": "GBP / USD 英镑",
    "USDJPY=X": "USD / JPY 日元",
    "7203.T": "Toyota 丰田汽车",
    "6758.T": "Sony 索尼",
    "9984.T": "SoftBank 软银",
    "000300": "CSI 300 沪深300",
    "000001": "SSE Composite 上证指数",
    "399001": "深证成指",
    "600519": "贵州茅台 Kweichow Moutai",
    "600036": "招商银行",
    "601318": "中国平安",
    "300750": "宁德时代",
    "000858": "五粮液",
    "0700.HK": "腾讯控股 Tencent",
    "9988.HK": "阿里巴巴 Alibaba",
    "1810.HK": "小米 Xiaomi",
}
INDEX = {"^GSPC", "^N225", "^HSI", "^IXIC", "^DJI"}
ETF = {"SPY", "QQQ", "IWM", "VOO", "DIA", "VTI", "GLD", "TLT", "IVV", "ARKK"}
CN_INDEX = {
    "sh:000300",
    "sh:000001",
    "sz:399001",
    "sz:399006",
    "sh:000016",
    "sh:000905",
}


class WatchSymbol(BaseModel):
    """代码标签可相同，缓存与订阅始终使用含产品、价格口径和来源的全键。"""

    key: str
    code: str
    name: str
    provider: Literal["binance", "yahoo_finance", "eastmoney"]
    market: str
    product: str
    basis: str
    adjustment: str
    currency: str
    timezone: str
    calendar: str
    intervals: list[str]


def symbol(key: str) -> WatchSymbol:
    """只接受规范代码，不能通过请求注入域名、合约类型或时间参数。"""
    prefix, _, code = key.partition(":")
    provider = "yahoo_finance"
    market, product, currency, zone, calendar = (
        "US",
        "equity",
        "USD",
        "America/New_York",
        "XNYS",
    )
    intervals = ["1m", "5m", "15m", "1h", "1d"]
    name = NAMES.get(code, code)
    if prefix in {"spot", "perp", "mark"} and re.fullmatch("[A-Z0-9]{2,16}USDT", code):
        provider = "binance"
        market, product, currency, zone, calendar = (
            "Crypto",
            ("spot" if prefix == "spot" else "usdt_perpetual"),
            "USDT",
            "UTC",
            "24/7",
        )
        intervals = list(SECONDS)
    elif prefix in {"sh", "sz", "hk"} and (
        key in CN_INDEX
        or re.fullmatch(
            {"sh": r"6\d{5}", "sz": r"[03]\d{5}", "hk": r"\d{4,5}\.HK"}[prefix], code
        )
    ):
        provider = "eastmoney"
        market, currency, zone, calendar = (
            ("HK", "HKD", "Asia/Hong_Kong", "XHKG")
            if prefix == "hk"
            else ("CN", "CNY", "Asia/Shanghai", "XSHG")
        )
        if key in CN_INDEX:
            product = "index"
        if key == "sz:000300":
            raise ValueError
        if key == "sz:000001":
            name = "平安银行"
        intervals = ["5m", "15m", "1h", "1d"]
    elif prefix == "yahoo":
        if code.endswith(".HK") or code == "^HSI":
            if code != "^HSI" and not re.fullmatch(r"\d{4,5}\.HK", code):
                raise ValueError
            market, currency, zone, calendar = "HK", "HKD", "Asia/Hong_Kong", "XHKG"
        elif re.fullmatch(r"\d{4}\.T", code) or code == "^N225":
            market, currency, zone, calendar = "JP", "JPY", "Asia/Tokyo", "XTKS"
        elif code == "^TNX":
            product, currency = "yield", "%"
        elif code in NAMES and code.endswith("=F"):
            market, product, zone, calendar = (
                "CME",
                "continuous_future",
                "America/Chicago",
                "CMES",
            )
        elif re.fullmatch("[A-Z]{6}=X", code):
            market, product, currency, zone, calendar = (
                "FX",
                "fx",
                code[3:6],
                "Europe/London",
                "24/5",
            )
        elif code not in INDEX and not re.fullmatch("[A-Z][A-Z0-9-]{0,9}", code):
            raise ValueError
        if code in INDEX:
            product = "index"
        elif code in ETF:
            product = "etf"
    else:
        raise ValueError
    return WatchSymbol(
        key=key,
        code=code,
        name=name,
        market=market,
        provider=provider,
        product=product,
        basis="mark" if prefix == "mark" else "trade",
        adjustment="split"
        if provider == "yahoo_finance" and product in {"equity", "etf"}
        else "none",
        currency=currency,
        timezone=zone,
        calendar=calendar,
        intervals=intervals,
    )


def search(text: str) -> list[WatchSymbol]:
    """名称匹配内置目录，精确代码可以直接访问目录之外的标的。"""
    query = text.strip().upper()
    matches = {}
    for code in dict.fromkeys([*NAMES, *sorted(ETF), query]):
        if query not in (code + " " + NAMES.get(code, "")).upper():
            continue
        if code == query and matches and code not in NAMES and code not in ETF:
            continue
        for prefix in ("spot", "perp", "mark", "sh", "sz", "hk", "yahoo"):
            if prefix == "yahoo" and code.endswith("USDT"):
                continue
            try:
                item = symbol(f"{prefix}:{code}")
            except ValueError:
                continue
            if query in (item.code + " " + item.name).upper():
                matches[item.key] = item
    if query and query in "平安银行":
        matches["sz:000001"] = symbol("sz:000001")
    return sorted(matches.values(), key=lambda item: item.code != query)


class WatchBar(BaseModel):
    """秒级半开边界，事件和接收时刻为毫秒。没有上游事件时间时保留空值。"""

    model_config = ConfigDict(allow_inf_nan=False, frozen=True)
    time: int
    end: int
    open: float
    high: float
    low: float
    close: float
    volume: float | None = Field(ge=0)
    event: int | None
    received: int
    closed: bool
    gap: bool = False

    @model_validator(mode="after")
    def checked(self):
        """拒绝颠倒的时间和异常高低价。"""
        if (
            self.time >= self.end
            or self.low > min(self.open, self.close)
            or self.high < max(self.open, self.close)
        ):
            raise ValueError("K 线区间异常")
        return self


class WatchQuote(BaseModel):
    """来源快照保留比较基准与单位，不以当前图表首根替代前收。"""

    model_config = ConfigDict(allow_inf_nan=False)
    key: str
    price: float
    previous: float | None
    basis: Literal["24h", "previous", "mark"]
    at: int
    low: float | None
    high: float | None
    status: Literal["open", "closed", "delayed"]
