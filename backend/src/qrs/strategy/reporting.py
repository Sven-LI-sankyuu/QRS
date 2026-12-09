"""按已有策略身份提供报告适配，保持平台与策略业务解释分离。"""

from __future__ import annotations

from typing import Any


class GenericReportingAdapter:
    """为没有额外报告规则的策略提供通用账户展示。"""

    inputs: set[str] = set()

    def checkpoint_context(self, state: dict[str, Any]) -> dict[str, Any]:
        """从已提交检查点提取少量报告状态，原始策略状态不进入通用投影。"""
        return {}

    def merge(self, name: str, previous: Any, incoming: Any) -> Any:
        """没有声明输入规则的策略拒绝合并私有表。"""
        raise ValueError(f"策略报告未声明输入合并规则: {name}")

    def decisions(self, audit: dict[str, Any]) -> list[dict[str, Any]]:
        """通用策略不解释未声明的私有诊断。"""
        return []

    def decision_notification_key(self, event: dict[str, Any]) -> str | None:
        """通用策略保留显式决策，策略可筛选业务上需要关注的子集。"""
        return str(event["row_key"])

    def notification_state(self, strategy: dict[str, Any]) -> dict[str, Any]:
        """返回需按变化提醒的业务状态；通用策略没有私有状态。"""
        return {}

    def order_rationale(self, context: dict[str, Any]) -> list[str]:
        """通用策略仅呈现意图已经记录的原因。"""
        return [str(context["intent"]["reason"])]

    def state_change_event(
        self, previous: dict[str, Any], current: dict[str, Any], at: str
    ) -> dict[str, Any] | None:
        """由策略解释自己的状态变化，平台负责持久化与发送。"""
        return None

    def prepared(
        self, tables: dict[str, Any], at: str, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """通用策略没有未声明的盘前私有数据。"""
        return {"market": None, "candidates": []}

    def describe(
        self,
        tables: dict[str, Any],
        prices: dict[str, Any],
        subscriptions: list[str],
        at: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """返回未声明额外指标的明确空业务片段。"""
        return {"market": None, "candidates": []}


def reporting_adapter(strategy_id: str) -> GenericReportingAdapter:
    """在单一工厂中解析策略报告能力，通用平台不包含策略分支。"""
    from qrs.strategy.definition.registry import get_strategy

    _, implementation, _ = get_strategy(strategy_id)
    factory = getattr(implementation, "reporting_adapter", GenericReportingAdapter)
    return factory()
