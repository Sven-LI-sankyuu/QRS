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


def convert(run, identity, output):
    """按原生逐笔先进先出配对，保存原始事实并调用统一验账器。"""
    run, output = Path(run), Path(output)
    if output.exists():
        raise ValueError("导出目标已存在")
    fills = pd.read_parquet(run / "trades.parquet").sort_values("datetime")
    daily = pd.read_parquet(run / "equity.parquet")
    meta = dict(identity)
    size = Decimal(str(meta["cost_model"]["contract_size"]))
    rate = Decimal(str(meta["cost_model"].get("commission_rate", 0)))
    slip = Decimal(str(meta["cost_model"].get("slippage_per_unit", 0)))
    decimals = meta["currency_decimals"]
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
    if any(queue for queue in queues.values()):
        raise ValueError("VN.py 期末仍有未结清持仓，不能导出要求结清的完整规范包")
    rows.sort(key=lambda row: (row["exit_time"], row["entry_time"], row["trade_id"]))
    output.mkdir(parents=True)
    (output / "raw").mkdir()
    # JSON 保留原生表中的全部行和字段，归档适配格式与来源一起冻结。
    tables = {}
    for name in ("trades", "equity", "weights", "orders"):
        source = run / (name + ".parquet")
        if source.is_file():
            pd.read_parquet(source).to_json(
                output / "raw" / (name + ".json"),
                orient="table",
                date_format="iso",
                force_ascii=False,
            )
    shutil.copyfile(run / "metrics.json", output / "raw" / "metrics.json")
    trades = pd.DataFrame(rows, columns=sorted(SCHEMAS["trades.parquet"]))
    tables["trades.parquet"] = trades
    cash_changes = defaultdict(Decimal)
    for row in rows:
        cash_changes[row["entry_session"]] += Decimal(row["entry_cash_pnl"])
        cash_changes[row["exit_session"]] += Decimal(row["net_pnl"]) - Decimal(
            row["entry_cash_pnl"]
        )
    cash = Decimal(str(meta["initial_capital"]))
    equity_rows = []
    for row in daily.to_dict(orient="records"):
        day = str(row["date"])[:10]
        cash += cash_changes[day]
        equity = Decimal(str(row["balance"])).quantize(quantum)
        equity_rows.append(
            {
                "session_date": day,
                "as_of": day + "T23:59:59+00:00",
                "cash": str(cash),
                "equity": str(equity),
                "unrealized_pnl": str(equity - cash),
            }
        )
    tables["daily_equity.parquet"] = pd.DataFrame(equity_rows)
    meta.update(
        schema_version="1.1",
        engine_id="vnpy",
        evidence_tier="reconciled_daily_equity",
        expected_sessions=[row["session_date"] for row in equity_rows],
    )
    meta["capabilities"] = {
        "has_daily_equity": True,
        "has_daily_cost_breakdown": False,
        "has_portfolio_weights": False,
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


if __name__ == "__main__":
    raise SystemExit(main())
