"""读取按序归档的期货账户证据，供正常运行器消费。

目录只接受不可变 JSON 文件；每项同时声明账户、顺序、观察时刻及事实类型。
文件来源由操作者核验，程序继续检查保证金、结算和换月的经济与身份一致性。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from qrs.contracts import StrictModel

from .futures_economics import (
    FuturesMarginEvidence,
    FuturesPositionBasisEvidence,
    FuturesSettlementEvidence,
)


class FuturesAccountFact(StrictModel):
    """描述一项待按正式事件事务写入的账户证据。"""

    sequence: int = Field(ge=1)
    kind: Literal[
        "futures_margin",
        "futures_settlement",
        "futures_position_basis",
        "contract_roll",
    ]
    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    observed_at: datetime
    payload: dict[str, Any]

    @model_validator(mode="after")
    def validate_fact(self) -> FuturesAccountFact:
        """检查时区、账户归属与各类证据的结构。"""
        if self.observed_at.tzinfo is None:
            raise ValueError("账户证据观察时刻必须带时区")
        evidence: (
            FuturesMarginEvidence
            | FuturesSettlementEvidence
            | FuturesPositionBasisEvidence
        )
        if self.kind == "futures_margin":
            evidence = FuturesMarginEvidence.model_validate(self.payload)
        elif self.kind == "futures_position_basis":
            evidence = FuturesPositionBasisEvidence.model_validate(self.payload)
        elif self.kind == "futures_settlement":
            evidence = FuturesSettlementEvidence.model_validate(self.payload)
        else:
            if not self.payload.get("source"):
                raise ValueError("换月证据缺少核验来源")
            return self
        if (
            evidence.account_digest != self.account_digest
            or evidence.observed_at > self.observed_at
        ):
            raise ValueError("账户证据归属不同或来源事实尚未发布")
        return self


def read_futures_account_facts(directory: Path) -> list[FuturesAccountFact]:
    """读取完整有序证据链；空缺、重号或未知字段直接失败。"""
    if not directory.is_dir():
        raise FileNotFoundError("期货账户证据目录不存在")
    facts = sorted(
        (
            FuturesAccountFact.model_validate_json(path.read_text())
            for path in directory.glob("*.json")
        ),
        key=lambda row: row.sequence,
    )
    if [row.sequence for row in facts] != list(range(1, len(facts) + 1)):
        raise ValueError("期货账户证据顺序存在空缺或重复")
    return facts
