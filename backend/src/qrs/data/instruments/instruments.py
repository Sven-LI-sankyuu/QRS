"""定义平台内部品种身份以及供应商、VN.py 与 IBKR 的映射规则。

当前版本只覆盖美元计价的美国股票。映射 revision 进入 Experiment 合同；IBKR
ConId 必须由 Gateway 合约查询确认，因此研究阶段只保存待校验的合约描述。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class InstrumentMapping(BaseModel):
    """保存一个品种在平台与外部系统中的稳定映射。"""

    model_config = ConfigDict(extra="forbid")

    revision: str
    instrument_id: str
    source_id: str
    source_symbol: str
    exchange: str
    vt_symbol: str
    currency: str
    ibkr_exchange: str
    ibkr_primary_exchange: str | None = None
    ibkr_conid: int | None = Field(default=None, gt=0)


def us_equity_mapping(
    source_id: str,
    source_symbol: str,
    revision: str = "us-equity-smart-v1",
) -> InstrumentMapping:
    """按冻结规则构造美国股票身份，保留 IBKR 合约确认位置。"""
    symbol = source_symbol.strip().upper()
    if not symbol or any(character.isspace() for character in symbol):
        raise ValueError(f"非法美国股票代码: {source_symbol!r}")
    if revision != "us-equity-smart-v1":
        raise ValueError(f"未知品种映射 revision: {revision}")
    return InstrumentMapping(
        revision=revision,
        instrument_id=f"us_equity:{symbol}",
        source_id=source_id,
        source_symbol=symbol,
        exchange="SMART",
        vt_symbol=f"{symbol}.SMART",
        currency="USD",
        ibkr_exchange="SMART",
    )
