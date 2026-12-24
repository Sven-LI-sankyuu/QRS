"""按用途合并内置能力与接入说明。仅本机读取必要字段，结果不携带配置值。"""

import os
from importlib.machinery import PathFinder
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from qrs.config import Settings
from qrs.data.assets.feeds import DEFINITIONS
from qrs.data.sources.provider_contracts import PROVIDER_CAPABILITIES
from qrs.data.transport.provider_transport import credentials
from qrs.data.transport.transport_policy import DEFAULTS, valid_sec_identity


class AccessItem(BaseModel):
    """用途标识用于翻译，键名和链接只来自平台常量。"""

    model_config = ConfigDict(frozen=True)
    purpose: Literal[
        "demo",
        "files",
        "yahoo_finance",
        "eastmoney",
        "csi",
        "tencent",
        "sse",
        "szse",
        "tdx",
        "stooq",
        "openbb_yfinance",
        "binance",
        "deribit",
        "sec",
        "fred",
        "alpaca",
        "alpaca_assets",
        "alpaca_stream",
        "massive",
        "ibkr",
        "ibkr_flex",
        "mt5_import",
        "mt5_bridge",
    ]
    provider: str
    tier: Literal["open", "identity", "signup", "client"]
    cost: Literal["local", "public", "registration", "plan", "broker"]
    official_url: str | None = None
    channel: Literal["none", "dotenv", "process", "private"] = "none"
    keys: tuple[str, ...] = ()
    frequencies: tuple[str, ...] = ()
    packages: tuple[str, ...] = ()
    client: str | None = None
    proxy_policy: bool = False


class AccessCheck(BaseModel):
    """只报告字段、依赖可发现性与检查范围，不推断登录、订阅或连通。"""

    configuration: Literal[
        "not_required",
        "missing",
        "partial",
        "invalid",
        "configured",
        "unchecked",
        "disabled",
    ]
    missing: tuple[str, ...] = ()
    missing_packages: tuple[str, ...] = ()
    connectivity: Literal["unchecked"] = "unchecked"


class AccessGuide(BaseModel):
    """公网只提供可分发说明，通知独立于数据目录。"""

    catalog: tuple[AccessItem, ...]
    reviewed: str
    notification_url: str
    checks: dict[str, AccessCheck] | None = None


def _item(purpose, provider, tier, cost, url=None, **options) -> AccessItem:
    """从内置合同取频率与传输策略，排除工作区注册和版本状态。"""
    capability = PROVIDER_CAPABILITIES.get(purpose, {})
    frequencies = {f.frequency for f in DEFINITIONS if f.provider == purpose}
    if capability.get("frequencies"):
        # 接入面板列出能向供应商请求的频率，池内还可有另行合成的周期。
        frequencies = set(capability["frequencies"])
    options.setdefault("frequencies", sorted(frequencies))
    return AccessItem(
        purpose=purpose,
        provider=provider,
        tier=tier,
        cost=cost,
        official_url=url,
        proxy_policy=purpose in DEFAULTS or purpose == "alpaca_assets",
        **options,
    )


_PAIR = ("ALPACA_API_KEY", "ALPACA_API_SECRET")
_MT5 = "https://www.metatrader5.com/en/terminal/help/startworking/acc_open"
_CATALOG = (
    _item("demo", "QRS", "open", "local"),
    _item("files", "CSV / Parquet", "open", "local"),
    _item(
        "yahoo_finance", "Yahoo Finance", "open", "public", "https://finance.yahoo.com/"
    ),
    _item("eastmoney", "东方财富", "open", "public", "https://quote.eastmoney.com/"),
    _item("csi", "中证指数", "open", "public", "https://www.csindex.com.cn/"),
    _item("tencent", "腾讯财经", "open", "public", "https://stockapp.finance.qq.com/"),
    _item(
        "tdx",
        "通达信",
        "open",
        "public",
        "https://www.tdx.com.cn/products/data/data/g4day/",
    ),
    _item(
        "sse",
        "上海证券交易所",
        "open",
        "public",
        "https://www.sse.com.cn/assortment/stock/list/share/",
    ),
    _item(
        "szse",
        "深圳证券交易所",
        "open",
        "public",
        "https://www.szse.cn/market/product/stock/list/index.html",
        packages=("openpyxl",),
    ),
    _item(
        "stooq", "Stooq", "open", "public", "https://stooq.com/", frequencies=("1d",)
    ),
    _item(
        "openbb_yfinance",
        "OpenBB · Yahoo Finance",
        "open",
        "public",
        "https://docs.openbb.co/",
        packages=("openbb_core", "openbb_yfinance", "yfinance", "curl_cffi"),
    ),
    _item(
        "binance",
        "Binance",
        "open",
        "public",
        "https://github.com/binance/binance-public-data",
    ),
    _item("deribit", "Deribit", "open", "public", "https://docs.deribit.com/"),
    _item(
        "sec",
        "SEC EDGAR",
        "identity",
        "public",
        "https://www.sec.gov/about/developer-resources",
        channel="dotenv",
        keys=("SEC_USER_AGENT",),
    ),
    _item(
        "fred",
        "FRED",
        "signup",
        "registration",
        "https://fred.stlouisfed.org/docs/api/api_key.html",
        channel="dotenv",
        keys=("FRED_API_KEY",),
    ),
    _item(
        "alpaca",
        "Alpaca",
        "signup",
        "plan",
        "https://app.alpaca.markets/",
        channel="dotenv",
        keys=_PAIR,
    ),
    _item(
        "alpaca_assets",
        "Alpaca",
        "signup",
        "plan",
        "https://docs.alpaca.markets/us/docs/working-with-assets",
        channel="dotenv",
        keys=(*_PAIR, "ALPACA_API_ENDPOINT"),
        frequencies=("snapshot",),
    ),
    _item(
        "alpaca_stream",
        "Alpaca",
        "signup",
        "plan",
        "https://docs.alpaca.markets/docs/about-market-data-api",
        channel="process",
        keys=_PAIR,
        frequencies=("1m", "event"),
    ),
    _item(
        "massive",
        "Massive",
        "signup",
        "plan",
        "https://massive.com/dashboard/api-keys",
        channel="dotenv",
        keys=("MASSIVE_API_KEY",),
    ),
    _item(
        "ibkr",
        "IBKR",
        "client",
        "broker",
        "https://ibkrcampus.com/campus/trading-lessons/installing-configuring-tws-for-the-api/",
        channel="process",
        keys=tuple(
            "QRS_IBKR_PAPER_" + k for k in ("HOST", "PORT", "CLIENT_ID", "ACCOUNT")
        ),
        client="IB Gateway / TWS",
        packages=("ibapi", "vnpy", "vnpy_ib"),
    ),
    _item(
        "ibkr_flex",
        "IBKR Flex",
        "client",
        "broker",
        "https://www.interactivebrokers.com/docs/web-api/flex-web-service/introduction",
        channel="private",
    ),
    _item("mt5_import", "MT5", "client", "local", _MT5),
    _item(
        "mt5_bridge",
        "MT5",
        "client",
        "broker",
        _MT5,
        channel="process",
        keys=("QRS_MT5_BRIDGE_TOKEN",),
        client="MetaTrader 5",
    ),
)


def _check(item: AccessItem, values: dict[str, str] | None) -> AccessCheck:
    """按实际读取位置检查必填项，校验失败不输出原始异常。"""
    # 仅查找顶层模块路径，避免触发交易引擎的导入钩子。
    packages = tuple(
        name for name in item.packages if PathFinder.find_spec(name) is None
    )
    if item.channel == "none":
        return AccessCheck(configuration="not_required", missing_packages=packages)
    if item.channel == "private":
        return AccessCheck(configuration="unchecked")
    if item.channel == "dotenv" and values is None:
        return AccessCheck(configuration="invalid", missing=item.keys)
    source = values if item.channel == "dotenv" else os.environ
    if item.purpose == "alpaca_stream":
        from qrs.data.sources.us.alpaca.stream import stream_keys

        source = dict(zip(_PAIR, stream_keys(), strict=True))
    missing = tuple(key for key in item.keys if not source.get(key))
    state = (
        "missing"
        if len(missing) == len(item.keys)
        else "partial"
        if missing
        else "configured"
    )
    try:
        if any(source.get(key) and not source[key].strip() for key in item.keys):
            state = "invalid"
        if (
            item.purpose == "sec"
            and not missing
            and not valid_sec_identity(source["SEC_USER_AGENT"])
        ):
            state = "invalid"
        if item.purpose == "alpaca_assets" and source.get("ALPACA_API_ENDPOINT"):
            from qrs.data.transport.provider_transport import alpaca_asset_url

            alpaca_asset_url(source["ALPACA_API_ENDPOINT"])
        if item.purpose == "ibkr" and not missing:
            from qrs.brokers.adapters.ibkr.ibkr import (
                TradingEnvironment,
                connection_config,
            )

            connection_config(TradingEnvironment.PAPER)
        if item.purpose == "mt5_bridge" and not missing:
            from qrs.brokers.adapters.mt5.bridge_server import valid_token

            if not valid_token(source["QRS_MT5_BRIDGE_TOKEN"]):
                state = "invalid"
    except ValueError:
        state = "invalid"
    return AccessCheck(configuration=state, missing=missing, missing_packages=packages)


def access_guide(settings: Settings | None = None) -> AccessGuide:
    """缺省仅返回静态目录，显式传入工作区时才运行本地检查。"""
    checks = None
    if settings is not None:
        from qrs.notifications import feishu_configuration

        try:
            values = credentials(settings)
        except (OSError, UnicodeError):
            values = None
        checks = {item.purpose: _check(item, values) for item in _CATALOG}
        try:
            status = feishu_configuration(settings)
        except FileNotFoundError:
            status = "missing"
        except (ValueError, TypeError, KeyError, OSError, yaml.YAMLError):
            status = "invalid"
        checks["feishu"] = AccessCheck(configuration=status)
    return AccessGuide(
        catalog=_CATALOG,
        reviewed="2026-12-14",
        notification_url="https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot",
        checks=checks,
    )
