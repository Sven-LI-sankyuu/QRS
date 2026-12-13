"""从 VN.py 冻结目录导出完整结清规范包，现金或金额无法对平时明确拒收。"""

import argparse
import json
import shutil
from collections import defaultdict, deque
from decimal import Decimal
from pathlib import Path

import pandas as pd

from qrs.experiment.artifacts.validate_bundle import (
    SCHEMAS,
    file_sha256,
    verify_external_bundle,
)


def paired_trade_rows(
    fills, cost_model, decimals=8, *, require_flat=True, open_lots=None
):
    """复用原生逐笔的先进先出配对；允许只投影已闭合分片，余仓保持原状。"""
    fills = fills.sort_values("datetime", kind="stable")
    size = Decimal(str(cost_model["contract_size"]))
    rate = Decimal(str(cost_model.get("commission_rate", 0)))
    slip = Decimal(str(cost_model.get("slippage_per_unit", 0)))
    quantum = Decimal(1).scaleb(-decimals)
    queues = defaultdict(deque)
    rows = []
    for fill in fills.to_dict(orient="records"):
        symbol = fill["vt_symbol"]
        at = pd.Timestamp(fill["datetime"]).isoformat()
        side = str(fill["direction"]).casefold()
        if side not in {"多", "long", "空", "short"}:
            raise ValueError("VN.py 成交方向无法识别")
        direction = 1 if side in {"多", "long"} else -1
        quantity = Decimal(str(fill["volume"]))
        price = Decimal(str(fill["price"]))
        queue = queues[symbol]
        while quantity and queue and queue[0]["direction"] != direction:
            opened = queue[0]
            amount = min(quantity, opened["quantity"])
            gross = (
                (price - opened["price"]) * amount * size * opened["direction"]
            ).quantize(quantum)
            commission = ((price + opened["price"]) * amount * size * rate).quantize(
                quantum
            )
            slippage = (2 * amount * size * slip).quantize(quantum)
            entry_cost = (
                opened["price"] * amount * size * rate + amount * size * slip
            ).quantize(quantum)
            row = {
                "trade_id": "pair-" + str(len(rows) + 1),
                "symbol": symbol,
                "entry_time": opened["at"],
                "exit_time": at,
                "entry_session": opened["at"][:10],
                "exit_session": at[:10],
                "side": "long" if opened["direction"] == 1 else "short",
                "quantity": str(amount),
                "entry_price": str(opened["price"]),
                "exit_price": str(price),
                "gross_pnl": str(gross),
                "net_pnl": str(gross - commission - slippage),
                "commission": str(commission),
                "fees": "0",
                "financing": "0",
                "slippage": str(slippage),
                "other_cash_adjustment": str(-slippage),
                "unknown_cost_reasons": json.dumps(
                    {"other_cash_adjustment": "VN.py 独立滑点模型入账"}
                    if slippage
                    else {},
                    ensure_ascii=False,
                ),
                "entry_cash_pnl": str(-entry_cost),
                "exit_reason": "signal",
            }
            rows.append(row)
            quantity -= amount
            opened["quantity"] -= amount
            if not opened["quantity"]:
                queue.popleft()
        if quantity:
            queue.append(
                {"at": at, "price": price, "quantity": quantity, "direction": direction}
            )
    if require_flat and any(queue for queue in queues.values()):
        raise ValueError("VN.py 期末仍有未结清持仓，不能导出要求结清的完整规范包")
    if open_lots is not None:
        for symbol, queue in queues.items():
            for item in queue:
                if item["direction"] != 1 or slip:
                    raise ValueError("期末余仓要求无借币、成交价含滑点")
                fee = (item["price"] * item["quantity"] * size * rate).quantize(quantum)
                open_lots.append(
                    dict(
                        trade_id=f"open-{len(open_lots) + 1}",
                        symbol=symbol,
                        side="long",
                        entry_time=item["at"],
                        entry_session=item["at"][:10],
                        entry_price=str(item["price"]),
                        quantity=str(item["quantity"]),
                        commission=str(fee),
                        entry_cash_pnl=str(-fee),
                    )
                )
    rows.sort(key=lambda row: (row["exit_time"], row["entry_time"], row["trade_id"]))
    return rows


def convert(run, identity, output):
    """按原生逐笔先进先出配对，保存原始事实并调用统一验账器。"""
    run, output = Path(run), Path(output)
    if output.exists():
        raise ValueError("导出目标已存在")
    fills = pd.read_parquet(run / "trades.parquet").sort_values("datetime")
    daily = pd.read_parquet(run / "equity.parquet")
    meta = dict(identity)
    spot = meta.get("market") == "spot" and meta["currency"] == "USDT"
    open_lots = []
    rows = paired_trade_rows(
        fills,
        meta["cost_model"],
        meta["currency_decimals"],
        require_flat=not spot,
        open_lots=open_lots,
    )
    output.mkdir(parents=True)
    (output / "raw").mkdir()
    # JSON 保留原生表中的全部行和字段，归档适配格式与来源一起冻结。
    tables = {}
    for name in (
        "trades",
        "equity",
        "weights",
        "orders",
        "positions",
        "reference_prices",
    ):
        source = run / (name + ".parquet")
        if source.is_file():
            pd.read_parquet(source).to_json(
                output / "raw" / (name + ".json"),
                orient="table",
                date_format="iso",
                force_ascii=False,
            )
    shutil.copyfile(run / "metrics.json", output / "raw" / "metrics.json")
    from .bundle_accounting import reconcile

    if open_lots:
        tables["open_lots.parquet"] = pd.DataFrame(open_lots)
    tables.update(reconcile(run, rows, daily, meta, open_lots=open_lots))
    tables["trades.parquet"] = pd.DataFrame(
        rows, columns=sorted(SCHEMAS["trades.parquet"])
    )
    meta.update(
        schema_version="1.2" if open_lots else "1.1",
        engine_id="vnpy",
        evidence_tier="reconciled_daily_equity",
    )
    meta["capabilities"] = {
        "has_daily_equity": True,
        "has_daily_cost_breakdown": False,
        "has_portfolio_weights": True,
        "has_intraday_orders": False,
        "has_tick_drawdown": False,
    }
    for name, frame in tables.items():
        frame.to_parquet(output / name, index=False)

    def record(path):
        """记录实际冻结字节，禁止以逻辑摘要代替原件摘要。"""
        return {
            "path": path.relative_to(output).as_posix(),
            "bytes": path.stat().st_size,
            "sha256": file_sha256(path),
        }

    meta["raw_files"] = [
        record(path) | {"role": "vnpy_" + path.stem, "scope": "core"}
        for path in sorted((output / "raw").iterdir())
    ]
    meta["table_files"] = [record(output / name) for name in tables]
    (output / "bundle_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2)
    )
    return verify_external_bundle(output)


def main():
    """从明确身份文件导出，只写入新目标目录。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = convert(args.run, json.loads(args.identity.read_text()), args.out)
    except (ValueError, OSError) as error:
        print(
            json.dumps({"status": "rejected", "reason": str(error)}, ensure_ascii=False)
        )
        return 2
    print(json.dumps({"status": "verified", "core_digest": result.core_digest}))
    return 0


def publish_run_bundle(directory, record, result):
    """在同一 Run 发布前冻结标准包并验账，不创建第二个实验或运行。"""
    import exchange_calendars as xcals

    from qrs.config import get_settings

    settings = get_settings()

    from qrs.data.research.input import frozen_feed_contract
    from qrs.io import write_json

    config = record.resolved_config
    data = config.data
    contract, _ = frozen_feed_contract(
        settings, f"{data.feed_id or data.dataset_id}@{data.revision}"
    )
    calendar = xcals.get_calendar(
        contract.calendar, start=data.start, end=data.end_exclusive
    )
    expected = (
        calendar.sessions_in_range(
            data.start, (pd.Timestamp(data.end_exclusive) - pd.Timedelta(days=1)).date()
        )
        .strftime("%Y-%m-%d")
        .tolist()
    )
    identity = dict(
        strategy_id=config.strategy_id,
        native_run_id=record.run_id,
        parameters=config.strategy_parameters,
        market=contract.topic,
        symbols=sorted(
            result.extra_artifacts["reference_prices.parquet"].vt_symbol.unique()
        ),
        timeframe=data.frequency,
        requested_start=str(data.start) + "T00:00:00+00:00",
        requested_end=str(data.end_exclusive) + "T00:00:00+00:00",
        actual_start=str(data.start) + "T00:00:00+00:00",
        actual_end=str(data.end_exclusive) + "T00:00:00+00:00",
        time_basis="utc",
        initial_capital=config.portfolio.capital,
        currency=contract.currency,
        currency_decimals=6,
        cost_model=dict(
            execution_model="vnpy_next_bar_limit",
            contract_size=config.execution.contract_size,
            commission_rate=config.cost.commission_rate,
            slippage_per_unit=config.cost.slippage,
            annual_borrow_rate=config.portfolio.annual_borrow_rate,
        ),
        native_metrics=dict(
            net_pnl=str(
                Decimal(str(result.metrics["total_net_pnl"])).quantize(
                    Decimal("0.000001")
                )
            )
        ),
        coverage_status="complete",
        expected_sessions=expected,
        performance=dict(
            periods_per_year=config.performance.periods_per_year or 240,
            annual_risk_free_rate=config.performance.annual_risk_free_rate,
        )
        if config.performance
        else dict(periods_per_year=240, annual_risk_free_rate=0),
    )
    if contract.topic == "spot":
        identity.update(
            currency_decimals=10,
            timeframe=config.strategy_parameters["frequency"],
            terminal_boundary="previous_session_close",
        )
        identity["native_metrics"]["net_pnl"] = str(
            Decimal(str(result.metrics["total_net_pnl"])).quantize(
                Decimal("0.0000000001")
            )
        )
    verified = convert(directory, identity, directory / "canonical")
    write_json(
        directory / "canonical-verification.json",
        dict(
            status="verified",
            core_digest=verified.core_digest,
            scope="Binance spot USDT; daily raw price marks and open lots"
            if contract.topic == "spot"
            else "closed US equity; daily independent positions and raw price marks",
        ),
    )
    return [
        "canonical-verification.json",
        *[
            p.relative_to(directory).as_posix()
            for p in sorted((directory / "canonical").rglob("*"))
            if p.is_file()
        ],
    ]


if __name__ == "__main__":
    raise SystemExit(main())
