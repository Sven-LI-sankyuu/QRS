"""把原生平均成本账本分配为闭仓分片与真实时刻现金事件，保留公司行动证据。"""

from collections import defaultdict
from decimal import ROUND_DOWN, Decimal, localcontext

ZERO = Decimal(0)


def pair_accounting(result, specs, quantum):
    """用足够精度分配闭仓来源，数量总和严格等于原生实际成交。"""
    with localcontext() as context:
        context.prec = 80
        return _pair_accounting(result, specs, quantum)


def _pair_accounting(result, specs, quantum):
    """按平均成本同比例平仓，分配融资、盯市、分红、拆股和退市清算。"""
    lots, trades, cash_events, marks = defaultdict(list), [], [], {}
    actions = {
        a["event_id"]: a
        for event in result["events"]
        for a in event.get("corporate_actions", [])
    }

    def close(symbol, delta, price, fee, at, reason="signal"):
        """同比例关闭各开仓来源，剩余穿零数量建立新方向仓位。"""
        direction = 1 if delta > 0 else -1
        remaining = abs(delta)
        fee_per_unit = fee / remaining
        group = lots[symbol]
        held = sum((lot["quantity"] for lot in group), ZERO)
        if group and group[0]["direction"] != direction:
            closed = min(held, remaining)
            tick = specs[symbol].volume_step.scaleb(-12)
            portions = [
                (closed * lot["quantity"] / held).quantize(tick, rounding=ROUND_DOWN)
                for lot in group
            ]
            residue = closed - sum(portions, ZERO)
            for index in range(len(group) - 1, -1, -1):
                extra = min(residue, group[index]["quantity"] - portions[index])
                portions[index] += extra
                residue -= extra
            if residue:
                raise ValueError("闭仓来源的数量分配未对平")
            for lot, quantity in zip(group, portions, strict=True):
                if not quantity:
                    continue
                trade_id = f"pair-{len(trades) + 1}"
                entry_fee = (lot["fee_per_unit"] * quantity).quantize(quantum)
                exit_fee = (fee_per_unit * quantity).quantize(quantum)
                gross = (
                    (price - lot["price"])
                    * quantity
                    * lot["direction"]
                    * specs[symbol].contract_size
                ).quantize(quantum)
                financing = sum(
                    (e["financing"] * quantity for e in lot["events"]), ZERO
                ).quantize(quantum)
                adjustments = sum(
                    (e["adjustment"] * quantity for e in lot["events"]), ZERO
                ).quantize(quantum)
                net = gross - entry_fee - exit_fee + financing + adjustments
                trades.append(
                    dict(
                        trade_id=trade_id,
                        symbol=symbol,
                        entry_time=lot["at"],
                        exit_time=at,
                        entry_session=lot["at"][:10],
                        exit_session=at[:10],
                        side="long" if lot["direction"] > 0 else "short",
                        quantity=str(quantity),
                        entry_price=str(lot["price"]),
                        exit_price=str(price),
                        gross_pnl=str(gross),
                        commission=str(entry_fee + exit_fee),
                        fees="0",
                        financing=str(financing),
                        slippage="0",
                        other_cash_adjustment=str(adjustments),
                        net_pnl=str(net),
                        entry_cash_pnl=str(-entry_fee),
                        unknown_cost_reasons='{"other_cash_adjustment":"原生公司行动现金事件"}'
                        if adjustments
                        else "{}",
                        exit_reason=reason,
                    )
                )
                flows = [(lot["at"], -entry_fee, "entry")]
                variations = []
                for event in lot["events"]:
                    flows.append(
                        (
                            event["at"],
                            (event["cash"] * quantity).quantize(quantum),
                            event["kind"],
                        )
                    )
                    variations.append(
                        (event["at"], (event["variation"] * quantity).quantize(quantum))
                    )
                flows.append(
                    (at, net - sum((amount for _, amount, _ in flows), ZERO), "exit")
                )
                for number, (moment, amount, kind) in enumerate(flows):
                    cash_events.append(
                        dict(
                            event_id=f"{trade_id}:{number}",
                            trade_id=trade_id,
                            event_time=moment,
                            session_date=moment[:10],
                            kind=kind,
                            amount=str(amount),
                        )
                    )
                marks[trade_id] = dict(
                    variations=variations, splits=list(lot["splits"])
                )
                lot["quantity"] -= quantity
            lots[symbol] = [lot for lot in group if lot["quantity"]]
            remaining -= closed
        if remaining:
            lots[symbol].append(
                dict(
                    at=at,
                    quantity=remaining,
                    direction=direction,
                    price=price,
                    fee_per_unit=fee_per_unit,
                    events=[],
                    splits=[],
                )
            )

    def distribute(
        symbol, at, cash, *, financing=ZERO, variation=ZERO, adjustment=ZERO, kind
    ):
        """仅向事件发生时实际在仓的来源分配现金，空仓外部资金流明确拒绝。"""
        total = sum((lot["quantity"] for lot in lots[symbol]), ZERO)
        if not total:
            if cash:
                raise ValueError("现金事件缺少实际持仓归属")
            return
        for lot in lots[symbol]:
            lot["events"].append(
                dict(
                    at=at,
                    cash=cash / total,
                    financing=financing / total,
                    variation=variation / total,
                    adjustment=adjustment / total,
                    kind=kind,
                )
            )

    for entry in result["statements"]:
        symbol, at = entry["symbol"], entry["occurred_at"]
        if entry["kind"] == "fill":
            close(
                symbol,
                Decimal(entry["quantity"]),
                Decimal(entry["price"]),
                Decimal(entry["commission"]),
                at,
            )
        elif entry["kind"] == "interest":
            cash, financing = (
                Decimal(entry["cash_amount"]),
                Decimal(entry.get("swap", "0")),
            )
            variation = Decimal(entry["realized_pnl"] or "0")
            if cash != financing + variation:
                raise ValueError("融资与盯市现金拆分未对平")
            distribute(
                symbol,
                at,
                cash,
                financing=financing,
                variation=variation,
                kind="settlement",
            )
        elif entry["kind"] == "adjustment" and entry["entry_id"] in actions:
            action = actions[entry["entry_id"]]
            split, dividend = (
                Decimal(str(action.get("split", 1))),
                Decimal(str(action.get("dividend", 0))),
            )
            signed = sum(
                (lot["quantity"] * lot["direction"] for lot in lots[symbol]), ZERO
            )
            amount = signed * dividend * specs[symbol].contract_size
            distribute(symbol, at, amount, adjustment=amount, kind="dividend")
            for lot in lots[symbol]:
                if split != 1:
                    lot["splits"].append((at, split))
                lot["quantity"] *= split
                lot["price"] /= split
                lot["fee_per_unit"] /= split
                for event in lot["events"]:
                    for key in ("cash", "financing", "variation", "adjustment"):
                        event[key] /= split
            if action.get("delist_price") is not None and signed:
                close(
                    symbol,
                    -signed * split,
                    Decimal(str(action["delist_price"])),
                    ZERO,
                    at,
                    "delisting",
                )
        else:
            raise ValueError("原生现金事件缺少可核验的归属合同")
    if any(lots.values()):
        raise ValueError("回放期末未结清，完整规范包要求明确终端平仓事件")
    trades.sort(key=lambda row: (row["exit_time"], row["entry_time"], row["trade_id"]))
    cash_events.sort(key=lambda row: (row["event_time"], row["event_id"]))
    return trades, cash_events, marks


def allocate_currency_rounding(result, trades, cash_events, quantum):
    """把分片量化与账户合计量化的最小货币单位差额归到已结清分片并留痕。"""
    import json

    import pandas as pd

    notes = []
    for snapshot in result["daily"]:
        if any(Decimal(q) for q in snapshot["quantities"].values()):
            continue
        at = pd.Timestamp(snapshot["observed_at"])
        cash = Decimal(result["initial_capital"]) + sum(
            (
                Decimal(e["amount"])
                for e in cash_events
                if pd.Timestamp(e["event_time"]) <= at
            ),
            ZERO,
        )
        delta = Decimal(snapshot["equity"]).quantize(quantum) - cash
        if not delta:
            continue
        candidates = [row for row in trades if pd.Timestamp(row["exit_time"]) <= at]
        if not candidates or abs(delta) > quantum * (
            len(candidates) + len(cash_events)
        ):
            raise ValueError("账户现金差异超过已知货币量化范围")
        trade = candidates[-1]
        trade["other_cash_adjustment"] = str(
            Decimal(trade["other_cash_adjustment"]) + delta
        )
        trade["net_pnl"] = str(Decimal(trade["net_pnl"]) + delta)
        reason = json.loads(trade["unknown_cost_reasons"])
        if Decimal(trade["other_cash_adjustment"]):
            reason["other_cash_adjustment"] = (
                "原生公司行动及分片与账户合计的货币量化分配"
            )
        else:
            reason.pop("other_cash_adjustment", None)
        trade["unknown_cost_reasons"] = json.dumps(reason, ensure_ascii=False)
        flow = next(
            e
            for e in cash_events
            if e["trade_id"] == trade["trade_id"] and e["kind"] == "exit"
        )
        flow["amount"] = str(Decimal(flow["amount"]) + delta)
        notes.append(
            dict(
                field="closed_cash",
                session_date=snapshot["session_date"],
                trade_id=trade["trade_id"],
                amount=str(delta),
            )
        )
    return notes
