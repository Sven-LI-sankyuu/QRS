"""用成交生命周期和独立行情复算结清标准包，权益差额不能充当估值证据。"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from qrs.experiment.artifacts.validate_bundle import SCHEMAS


def reconcile(
    run: Path,
    rows: list[dict[str, Any]],
    daily: pd.DataFrame,
    meta: dict[str, Any],
    *,
    open_lots=(),
) -> dict[str, pd.DataFrame]:
    """独立核验逐日数量、费用、利润现金及浮盈，再与原生权益对平。"""
    precision = Decimal(1).scaleb(-meta["currency_decimals"])
    prices = pd.read_parquet(run / "reference_prices.parquet")
    prices["date"] = prices.date.astype(str).str[:10]
    expected = meta["expected_sessions"]
    if daily.date.astype(str).str[:10].tolist() != expected:
        raise ValueError("原生结果未完整覆盖冻结的期望日历")
    price_map = {
        (r.date, r.vt_symbol): Decimal(str(r.close)) for r in prices.itertuples()
    }
    if len(price_map) != len(prices):
        raise ValueError("独立价格主键重复")
    size = Decimal(str(meta["cost_model"]["contract_size"]))
    cash_changes: defaultdict[str, Decimal] = defaultdict(Decimal)
    events, marks, equity_rows = [], [], []
    for row in rows:
        row["_financing"] = Decimal(0)
        entry = Decimal(row["entry_cash_pnl"])
        exit_cash = Decimal(row["net_pnl"]) - entry
        for suffix, at, day, amount in (
            ("entry", row["entry_time"], row["entry_session"], entry),
            ("exit", row["exit_time"], row["exit_session"], exit_cash),
        ):
            events.append(
                dict(
                    event_id=row["trade_id"] + "-" + suffix,
                    trade_id=row["trade_id"],
                    kind=suffix,
                    event_time=at,
                    session_date=day,
                    amount=str(amount),
                )
            )
            cash_changes[day] += amount
    for lot in open_lots:
        events.append(
            dict(
                event_id=lot["trade_id"] + "-entry",
                trade_id=lot["trade_id"],
                kind="entry",
                event_time=lot["entry_time"],
                session_date=lot["entry_session"],
                amount=lot["entry_cash_pnl"],
            )
        )
        cash_changes[lot["entry_session"]] += Decimal(lot["entry_cash_pnl"])
    cash = Decimal(str(meta["initial_capital"]))
    references = []
    for native in daily.to_dict(orient="records"):
        day = str(native["date"])[:10]
        active = [
            row for row in rows if row["entry_session"] <= day < row["exit_session"]
        ]
        active.extend(r for r in open_lots if r["entry_session"] <= day)
        as_of = (
            (pd.Timestamp(day, tz="UTC") + pd.Timedelta(days=1)).isoformat()
            if meta.get("terminal_boundary") == "previous_session_close"
            else day + "T23:59:59+00:00"
        )
        values = {
            row["trade_id"]: Decimal(row["quantity"])
            * price_map[(day, row["symbol"])]
            * size
            for row in active
        }
        for column, candidates in (
            ("borrow_cost", [row for row in active if row["side"] == "short"]),
            ("financing_cost", active),
        ):
            charge = Decimal(str(native.get(column, 0))).quantize(precision)
            if not charge:
                continue
            notional = sum((values[row["trade_id"]] for row in candidates), Decimal(0))
            if not notional:
                raise ValueError("非零融资成本缺少对应在持仓位")
            allocated = Decimal(0)
            for i, row in enumerate(candidates):
                part = (
                    charge - allocated
                    if i == len(candidates) - 1
                    else (charge * values[row["trade_id"]] / notional).quantize(
                        precision
                    )
                )
                allocated += part
                row["_financing"] -= part
                cash_changes[day] -= part
                events.append(
                    dict(
                        event_id=row["trade_id"] + "-" + column + "-" + day,
                        trade_id=row["trade_id"],
                        kind="financing",
                        event_time=day + "T23:59:58+00:00",
                        session_date=day,
                        amount=str(-part),
                    )
                )
        floating = Decimal(0)
        for row in active:
            direction = 1 if row["side"] == "long" else -1
            marked = (
                (price_map[(day, row["symbol"])] - Decimal(row["entry_price"]))
                * Decimal(row["quantity"])
                * size
                * direction
            ).quantize(precision)
            floating += marked
            marks.append(
                dict(
                    session_date=day,
                    trade_id=row["trade_id"],
                    quantity=row["quantity"],
                    marked_pnl=str(marked),
                )
            )
        for symbol in meta["symbols"]:
            references.append(
                dict(
                    session_date=day,
                    as_of=as_of,
                    symbol=symbol,
                    close=str(price_map[(day, symbol)]),
                )
            )
        cash += cash_changes[day]
        balance = (cash + floating).quantize(precision)
        if abs(
            balance - Decimal(str(native["balance"])).quantize(precision)
        ) > precision * max(1, len(rows)):
            raise ValueError(f"{day} 独立成交/费用/持仓估值与原生权益不符")
        equity_rows.append(
            dict(
                session_date=day,
                as_of=as_of,
                cash=str(cash.quantize(precision)),
                equity=str(balance),
                unrealized_pnl=str(floating),
            )
        )
    for row in rows:
        financing = row.pop("_financing")
        row["financing"] = str(financing)
        row["net_pnl"] = str(Decimal(row["net_pnl"]) + financing)
    events.sort(key=lambda row: (row["event_time"], row["event_id"]))
    marks.sort(key=lambda row: (row["session_date"], row["trade_id"]))
    references.sort(key=lambda row: (row["session_date"], row["symbol"]))
    return {
        "daily_equity.parquet": pd.DataFrame(equity_rows),
        "daily_positions.parquet": pd.DataFrame(
            marks, columns=sorted(SCHEMAS["daily_positions.parquet"])
        ),
        "reference_prices.parquet": pd.DataFrame(references),
        "cash_events.parquet": pd.DataFrame(
            events, columns=sorted(SCHEMAS["cash_events.parquet"])
        ),
    }
