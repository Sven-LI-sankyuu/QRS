"""连乘已核验的账户收益区间，保持资金进出与投资损益分离。

来源适配器提供统一的期初、期末、时间加权收益率及净外部资金；计算不读取
券商原文。未知区间保留空值，完整区间的收益与回撤可供目录和详情共同使用。
"""

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class ExternalFlowValuation:
    """一笔外部资金活动在账户基币下的流入额和前后权益。"""

    identity: str
    at: datetime
    amount: Decimal
    before: Decimal
    after: Decimal
    currency: str

    def __post_init__(self):
        """估值必须处在同一资金边界，两端差额与实际资金活动一致。"""
        if not self.identity or self.at.utcoffset() is None or not self.currency:
            raise ValueError("资金边界缺少身份、币种或时区")
        if not all(v.is_finite() for v in (self.before, self.after, self.amount)):
            raise ValueError("资金边界金额无效")
        if min(self.before, self.after) < 0 or self.after - self.before != self.amount:
            raise ValueError("资金边界前后估值与资金活动不符")


@dataclass(frozen=True)
class AccountReturnPeriod:
    """一段账户估值之间的已知收益事实，外部资金未知时保留 None。"""

    start_at: datetime
    end_at: datetime
    opening_equity: Decimal
    closing_equity: Decimal
    return_percent: Decimal | None
    external_flow: Decimal | None
    observed_at: datetime
    currency: str
    source_ref: str
    has_external_flows: bool | None = None

    flow_valuations: tuple[ExternalFlowValuation, ...] = ()

    def __post_init__(self):
        """拒绝错误时间、币种、非有限金额及低于负百分之百的收益。"""
        if (
            any(
                t.tzinfo is None for t in (self.start_at, self.end_at, self.observed_at)
            )
            or self.end_at <= self.start_at
        ):
            raise ValueError("账户收益区间时间无效")
        values = (
            self.opening_equity,
            self.closing_equity,
            self.return_percent,
            self.external_flow,
        )
        if any(v is not None and not v.is_finite() for v in values):
            raise ValueError("账户收益区间包含非有限金额")
        if (
            self.opening_equity < 0
            or self.closing_equity < 0
            or self.return_percent is not None
            and self.return_percent < -100
        ):
            raise ValueError("账户收益区间金额或收益无效")
        if self.has_external_flows is False and self.external_flow not in {
            None,
            Decimal(0),
        }:
            raise ValueError("收益区间的资金金额与事件标记冲突")

        if not self.currency or not self.source_ref:
            raise ValueError("账户收益期间缺少币种或来源")
        if self.flow_valuations:
            if self.has_external_flows is not True or self.external_flow is None:
                raise ValueError("逐笔估值必须关联已核对的全期资金活动")
            flows = self.flow_valuations
            if (
                len({flow.identity for flow in flows}) != len(flows)
                or any(
                    flow.currency != self.currency
                    or not self.start_at < flow.at <= self.end_at
                    for flow in flows
                )
                or any(
                    left.at >= right.at
                    for left, right in zip(flows, flows[1:], strict=False)
                )
            ):
                raise ValueError("资金边界身份、币种、时间或排序无效")
            if sum(flow.amount for flow in flows) != self.external_flow:
                raise ValueError("逐笔资金合计与期间总额不符")

    def return_factor(self):
        """优先使用官方时间加权收益，否则按完整的资金边界分段连乘。"""
        if self.return_percent is not None:
            return 1 + self.return_percent / 100
        if self.has_external_flows is False and self.external_flow == 0:
            return (
                self.closing_equity / self.opening_equity
                if self.opening_equity
                else None
            )
        if not self.flow_valuations:
            return None
        factor, opening = Decimal(1), self.opening_equity
        for flow in self.flow_valuations:
            if opening <= 0:
                return None
            factor *= flow.before / opening
            opening = flow.after
        return factor * self.closing_equity / opening if opening > 0 else None


def account_return_path(
    points, periods, baseline_at, currency, through, no_external_flows=False
):
    """从明确期初连接收益事实；跨越未知资金区间时停止确认后续收益。"""
    if through.utcoffset() is None or baseline_at.utcoffset() is None:
        raise ValueError("收益查询时间必须带时区")
    rows = {}
    for point in points:
        at = datetime.fromisoformat(point["at"])
        if at.utcoffset() is None:
            raise ValueError("账户估值时间必须带时区")
        if at > through:
            continue
        equity = Decimal(str(point["equity"]))
        if at in rows and rows[at] != equity:
            raise ValueError("同一时刻对应不同的账户估值")
        rows[at] = equity
    if any(
        at.tzinfo is None or not value.is_finite() or value < 0
        for at, value in rows.items()
    ):
        raise ValueError("账户收益估值的时间或金额无效")
    if baseline_at not in rows or rows[baseline_at] <= 0:
        raise ValueError("收益计算缺少有限正期初")
    initial = rows[baseline_at]
    latest_at = max(rows)
    level, peak, net_flow = Decimal(1), Decimal(1), Decimal(0)
    anchor_at, anchor_equity = baseline_at, initial
    known = {baseline_at: dict(return_percent=0.0, drawdown_percent=0.0, pnl=0.0)}
    intervals = []
    candidates = sorted(
        (
            p
            for p in periods
            if p.observed_at <= through and baseline_at < p.end_at <= latest_at
        ),
        key=lambda p: p.end_at,
    )
    selected = {}
    for period in candidates:
        old = selected.get(period.end_at)
        if old is not None:
            if (
                replace(
                    old, observed_at=period.observed_at, source_ref=period.source_ref
                )
                != period
            ):
                raise ValueError("相同收益区间对应不同的账户事实")
        else:
            selected[period.end_at] = period
    eligible = list(selected.values())
    if any(p.currency != currency for p in eligible):
        raise ValueError("账户收益区间币种与账户不符")
    if no_external_flows and any(
        p.start_at >= baseline_at
        and (p.has_external_flows is True or p.external_flow not in {None, Decimal(0)})
        for p in eligible
    ):
        raise ValueError("无外部资金声明与权威流水冲突")
    pnl, pnl_at = Decimal(0), baseline_at
    return_at = baseline_at
    for period in eligible:
        if period.start_at < baseline_at and anchor_at == baseline_at:
            if period.has_external_flows is not False or period.external_flow != 0:
                break
            factor = period.closing_equity / initial
        elif period.start_at == anchor_at and period.opening_equity == anchor_equity:
            factor = period.return_factor()
        else:
            break
        if period.end_at in rows and rows[period.end_at] != period.closing_equity:
            # 展示快照使用浮点值，按相同序列化精度核对十进制来源。
            if float(rows[period.end_at]) != float(period.closing_equity):
                raise ValueError("账户快照与收益区间的期末估值冲突")
        if level is not None and factor is not None:
            intervals.append((anchor_at, period, level, anchor_equity, peak))
            level *= factor
            peak = max(peak, level)
            return_at = period.end_at
        else:
            level = None
        net_flow = (
            net_flow + period.external_flow
            if net_flow is not None and period.external_flow is not None
            else None
        )
        amount = (
            period.closing_equity - initial - net_flow if net_flow is not None else None
        )
        if amount is not None:
            pnl, pnl_at = amount, period.end_at
        known[period.end_at] = dict(
            return_percent=float((level - 1) * 100) if level is not None else None,
            drawdown_percent=None,
            pnl=float(amount) if amount is not None else None,
        )
        anchor_at, anchor_equity = period.end_at, period.closing_equity
    for at, equity in sorted(rows.items()):
        if at < baseline_at:
            continue
        if no_external_flows:
            known[at] = dict(
                return_percent=float((equity / initial - 1) * 100),
                pnl=float(equity - initial),
            )
        elif at not in known:
            match = next(
                (
                    (start, p, base, opening, old_peak)
                    for start, p, base, opening, old_peak in intervals
                    if start < at < p.end_at
                    and p.has_external_flows is False
                    and opening > 0
                ),
                None,
            )
            if match:
                _, _, base, opening, old_peak = match
                current = base * equity / opening
                known[at] = dict(
                    return_percent=float((current - 1) * 100),
                    drawdown_percent=float(
                        (current / max(old_peak, current) - 1) * 100
                    ),
                    pnl=None,
                )
    running_peak = Decimal(1)
    for at in sorted(known):
        if known[at]["return_percent"] is None:
            continue
        current = 1 + Decimal(str(known[at]["return_percent"])) / 100
        running_peak = max(running_peak, current)
        known[at]["drawdown_percent"] = float((current / running_peak - 1) * 100)
    if no_external_flows:
        return_at = pnl_at = latest_at
        pnl, net_flow = rows[latest_at] - initial, Decimal(0)
    confirmed = return_at > baseline_at or latest_at == baseline_at
    result = known[return_at] if confirmed else None
    status = (
        "verified"
        if confirmed and return_at == latest_at
        else "partial"
        if confirmed
        else "unavailable"
    )
    reason = (
        "已按时间加权收益剔除出入金影响"
        if status == "verified"
        else "尾段等待资金流与收益率核验"
        if status == "partial"
        else "缺少可连接的资金流与收益率事实"
    )
    return dict(
        by_at=known,
        change_percent=result["return_percent"] if result else None,
        pnl=float(pnl) if pnl_at > baseline_at or latest_at == baseline_at else None,
        pnl_as_of=pnl_at.isoformat()
        if pnl_at > baseline_at or latest_at == baseline_at
        else None,
        normalized_equity=1 + result["return_percent"] / 100 if result else None,
        current_drawdown_percent=result["drawdown_percent"] if result else None,
        observed_max_drawdown_percent=min(
            (
                p["drawdown_percent"]
                for p in known.values()
                if p["drawdown_percent"] is not None
            ),
            default=None,
        )
        if confirmed
        else None,
        net_external_flow=float(net_flow)
        if net_flow is not None and (pnl_at > baseline_at or latest_at == baseline_at)
        else None,
        return_verified=status == "verified",
        return_status=status,
        return_as_of=return_at.isoformat() if confirmed else None,
        return_reason=reason,
    )
