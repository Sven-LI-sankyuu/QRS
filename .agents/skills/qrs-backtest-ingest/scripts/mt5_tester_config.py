"""从明确的历史测试参数生成 MT5 启动配置，只准本地测试器执行一组回放。"""

from __future__ import annotations

import argparse
import re
from configparser import ConfigParser
from datetime import date
from decimal import Decimal
from pathlib import Path


def tester_config(
    expert: str,
    preset: str,
    symbol: str,
    period: str,
    model: int,
    start: date,
    end: date,
    deposit: Decimal,
    currency: str,
    leverage: int,
) -> ConfigParser:
    """白名单生成策略测试器配置，关闭图表自动交易、动态库和远程计算代理。"""
    if not re.fullmatch(r"[\w .-]+\.ex5", expert) or not re.fullmatch(
        r"[\w .-]+\.set", preset
    ):
        raise ValueError("需要测试器目录中的程序和参数文件名")
    if not re.fullmatch(r"[\w.#@+-]+", symbol) or not re.fullmatch(
        r"[A-Z]{3}", currency
    ):
        raise ValueError("品种或账户币种格式无效")
    if period not in {"M1", "M10", "M15", "H1", "H4", "D1"} or model not in {
        0,
        1,
        2,
        4,
    }:
        raise ValueError("周期或测试模型不受此适配器支持")
    if start >= end or not deposit.is_finite() or deposit <= 0 or leverage <= 0:
        raise ValueError("日期、入金和杠杆必须有效")
    config = ConfigParser(interpolation=None)
    config.optionxform = str
    config["Experts"] = {"AllowLiveTrading": "0", "AllowDllImport": "0"}
    config["Tester"] = {
        "Expert": expert,
        "ExpertParameters": preset,
        "Symbol": symbol,
        "Period": period,
        "Model": str(model),
        "Optimization": "0",
        "ForwardMode": "0",
        "Visual": "0",
        "FromDate": start.strftime("%Y.%m.%d"),
        "ToDate": end.strftime("%Y.%m.%d"),
        "Deposit": str(deposit),
        "Currency": currency,
        "Leverage": f"1:{leverage}",
        "UseLocal": "1",
        "UseRemote": "0",
        "UseCloud": "0",
        "Report": "tester-report",
        "ReplaceReport": "0",
        "ShutdownTerminal": "1",
    }
    return config


def main() -> int:
    """输出无凭据的 Unicode 配置；文件已存在时退出并保留旧配置。"""
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("expert", "preset", "symbol", "period", "currency"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--model", type=int, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--deposit", type=Decimal, required=True)
    parser.add_argument("--leverage", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = vars(parser.parse_args())
    destination = args.pop("out")
    try:
        config = tester_config(**args)
        with destination.open("x", encoding="utf-16", newline="\r\n") as stream:
            config.write(stream, space_around_delimiters=False)
    except (OSError, ValueError) as error:
        parser.exit(2, f"测试器配置失败：{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
