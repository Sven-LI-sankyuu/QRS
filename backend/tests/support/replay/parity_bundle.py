"""把回放逐笔事实配对为 Canonical v1.1；保存原件并用独立验账器核对后发布。"""

import hashlib
import json
from bisect import bisect_left
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import pandas as pd

from qrs.experiment.artifacts import validate_bundle


def write_parity_bundle(
    result,
    *,
    identity,
    specs,
    output: Path,
    expected_sessions,
    model_paths=(),
    forecast_frame=None,
):
    """按原生平均成本分配闭仓分片与真实现金时刻，独立验账后才能发布。"""
    from qrs.experiment.artifacts.external_bundle import verify_external_bundle

    output = Path(output)
    meta = {k: v for k, v in identity.items() if k != "name"}
    if meta["engine_id"] != "fixture_replay":
        raise ValueError("回放结果的正式引擎身份必须为 qrs_parity")
    from .parity_accounting import allocate_currency_rounding, pair_accounting

    quantum = Decimal(1).scaleb(-meta["currency_decimals"])
    for snapshot in result["daily"]:
        at = pd.Timestamp(snapshot["observed_at"])
        cash = Decimal(str(meta["initial_capital"])) + sum(
            (
                Decimal(entry["cash_amount"])
                for entry in result["statements"]
                if pd.Timestamp(entry["occurred_at"]) <= at
            ),
            Decimal(0),
        )
        if cash.quantize(quantum) != Decimal(snapshot["cash"]).quantize(quantum):
            raise ValueError("原生现金与实际流水未对平")
        equity = cash
        for symbol, raw_quantity in snapshot["quantities"].items():
            quantity = Decimal(raw_quantity)
            mark = Decimal(snapshot["marks"][symbol]["bid" if quantity >= 0 else "ask"])
            if result["account_type"] == "equity_cash":
                equity += quantity * mark * specs[symbol].contract_size
            elif result["account_type"] == "margin_netting":
                equity += (
                    quantity
                    * (mark - Decimal(snapshot["average_prices"][symbol]))
                    * specs[symbol].contract_size
                )
            else:
                raise ValueError("原生回放缺少已实现的账户类型")
        if equity.quantize(quantum) != Decimal(snapshot["equity"]).quantize(quantum):
            raise ValueError("原生权益与现金、持仓估值未对平")
    rows, cash_events, mark_events = pair_accounting(result, specs, quantum)
    rounding = allocate_currency_rounding(
        dict(result, initial_capital=str(meta["initial_capital"])),
        rows,
        cash_events,
        quantum,
    )
    endpoints = [pd.Timestamp(row["observed_at"]) for row in result["daily"]]

    def session_for(moment):
        """按冻结日终观察边界归属夜盘现金流，保留实际交易日标签。"""
        index = bisect_left(endpoints, pd.Timestamp(moment))
        if index == len(endpoints):
            raise ValueError("成交或现金事件晚于最终日终观察")
        return result["daily"][index]["session_date"]

    for trade in rows:
        trade["entry_session"] = session_for(trade["entry_time"])
        trade["exit_session"] = session_for(trade["exit_time"])
    for event in cash_events:
        event["session_date"] = session_for(event["event_time"])
    changes = defaultdict(Decimal)
    for row in cash_events:
        changes[row["session_date"]] += Decimal(row["amount"])
    cash, daily = Decimal(str(meta["initial_capital"])), []
    for snapshot in result["daily"]:
        day = snapshot["session_date"]
        cash += changes[day]
        equity = Decimal(snapshot["equity"]).quantize(quantum)
        daily.append(
            dict(
                session_date=day,
                as_of=snapshot["observed_at"],
                cash=str(cash),
                equity=str(equity),
                unrealized_pnl=str(equity - cash),
            )
        )
    position_rows, weight_rows = [], []
    for snapshot, account in zip(result["daily"], daily, strict=True):
        at = pd.Timestamp(snapshot["observed_at"])
        marked_total = Decimal(0)
        for trade in rows:
            if (
                pd.Timestamp(trade["entry_time"])
                <= at
                < pd.Timestamp(trade["exit_time"])
            ):
                symbol = trade["symbol"]
                direction = 1 if trade["side"] == "long" else -1
                mark = Decimal(
                    snapshot["marks"][symbol]["bid" if direction > 0 else "ask"]
                )
                for split_at, ratio in mark_events[trade["trade_id"]]["splits"]:
                    if at < pd.Timestamp(split_at):
                        mark /= ratio
                pnl = (
                    (mark - Decimal(trade["entry_price"]))
                    * Decimal(trade["quantity"])
                    * direction
                    * specs[symbol].contract_size
                ).quantize(quantum)
                pnl -= sum(
                    (
                        value
                        for moment, value in mark_events[trade["trade_id"]][
                            "variations"
                        ]
                        if pd.Timestamp(moment) <= at
                    ),
                    Decimal(0),
                )
                position_rows.append(
                    dict(
                        session_date=account["session_date"],
                        trade_id=trade["trade_id"],
                        quantity=trade["quantity"],
                        marked_pnl=str(pnl),
                    )
                )
                marked_total += pnl
        delta = Decimal(account["unrealized_pnl"]) - marked_total
        if delta:
            candidates = [
                row
                for row in position_rows
                if row["session_date"] == account["session_date"]
            ]
            if not candidates or abs(delta) > quantum * (
                len(rows) + len(cash_events) + len(candidates)
            ):
                raise ValueError("原始报价与在仓分片未实现盈亏不同")
            candidates[-1]["marked_pnl"] = str(
                Decimal(candidates[-1]["marked_pnl"]) + delta
            )
            rounding.append(
                dict(
                    field="marked_pnl",
                    session_date=account["session_date"],
                    trade_id=candidates[-1]["trade_id"],
                    amount=str(delta),
                )
            )
        for symbol in sorted(specs):
            quantity = Decimal(snapshot["quantities"].get(symbol, "0"))
            mark = Decimal(snapshot["marks"][symbol]["bid" if quantity >= 0 else "ask"])
            weight_rows.append(
                dict(
                    session_date=account["session_date"],
                    symbol=symbol,
                    weight=float(
                        quantity
                        * mark
                        * specs[symbol].contract_size
                        / Decimal(snapshot["equity"])
                    ),
                )
            )
    if not daily:
        raise ValueError("正式回放缺少日终事实")
    meta.update(
        schema_version="1.1",
        actual_start=meta["requested_start"],
        actual_end=meta["requested_end"],
        coverage_status="complete",
        evidence_tier="reconciled_daily_equity",
        expected_sessions=[r["session_date"] for r in daily],
        native_metrics={},
        capabilities=dict(
            has_daily_equity=True,
            has_daily_cost_breakdown=False,
            has_portfolio_weights=True,
            has_intraday_orders=False,
            has_tick_drawdown=False,
        ),
    )
    if meta["expected_sessions"] != list(expected_sessions):
        raise ValueError("回放日终覆盖与独立冻结日历不同")
    output.mkdir(parents=True, exist_ok=False)
    (output / "raw").mkdir()
    public_result = dict(
        result,
        currency_rounding=rounding,
        daily=[
            {k: v for k, v in row.items() if k != "account_id"}
            for row in result["daily"]
        ],
    )
    (output / "raw/replay.json").write_text(
        json.dumps(public_result, sort_keys=True, ensure_ascii=False, indent=2)
    )
    import shutil

    for path in model_paths:
        path = Path(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != path.stem:
            raise ValueError("输入模型文件摘要不符")
        shutil.copyfile(path, output / "raw" / ("model-" + path.name))
    if forecast_frame is not None:
        from qrs.experiment.artifacts.forecast_artifacts import write_forecast_evidence

        write_forecast_evidence(
            output, forecast_frame, meta["cost_model"]["factor_data"]
        )
    tables = {
        "trades.parquet": pd.DataFrame(
            rows, columns=sorted(validate_bundle.SCHEMAS["trades.parquet"])
        ),
        "daily_equity.parquet": pd.DataFrame(daily),
    }
    tables["cash_events.parquet"] = pd.DataFrame(
        cash_events,
        columns=[
            "event_id",
            "event_time",
            "session_date",
            "trade_id",
            "kind",
            "amount",
        ],
    )
    tables["daily_positions.parquet"] = pd.DataFrame(
        position_rows, columns=["session_date", "trade_id", "quantity", "marked_pnl"]
    )
    tables["weights.parquet"] = pd.DataFrame(weight_rows)
    for name, frame in tables.items():
        if name == "daily_positions.parquet":
            frame = frame.sort_values(["session_date", "trade_id"])
        frame.to_parquet(output / name, index=False)

    def record(path):
        """对实际文件字节签名，原件与标准表共用清单格式。"""
        return dict(
            path=path.relative_to(output).as_posix(),
            bytes=path.stat().st_size,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        )

    meta["raw_files"] = [
        dict(
            record(path),
            role=(
                "parity_replay"
                if path.name == "replay.json"
                else "factor_predictions"
                if path.name == "predictions.json"
                else "factor_definition"
                if path.name == "prediction-definition.json"
                else "model_artifact"
            ),
            scope="core",
        )
        for path in sorted((output / "raw").iterdir())
    ]
    meta["table_files"] = [record(output / name) for name in tables]
    (output / "bundle_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2)
    )
    verified = verify_external_bundle(output)
    if Decimal(verified.daily_equity.iloc[-1].equity) != Decimal(
        result["daily"][-1]["equity"]
    ).quantize(quantum):
        raise ValueError("规范日终与原生账户末值不一致")
    return verified
