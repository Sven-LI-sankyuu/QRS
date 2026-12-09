"""比较两份已验账规范包，严格检验零摩擦一致性并量化四项收益差。"""

import argparse
import json
import sys
from decimal import Decimal

from qrs.experiment.artifacts.validate_bundle import (
    BundleValidationError,
    decimal,
    timestamp,
    verify_external_bundle,
)


def amount(row, field):
    """数值缺失须阻断归因，金额单位由包合同固定。"""
    return decimal(row[field], field)


def compare(
    left,
    right,
    *,
    stage="A",
    tick_size=Decimal("0.01"),
    timestamp_offset_seconds=0,
    baseline=None,
):
    """先核验共同冻结输入，再执行成交一致或有来源的摩擦差分门禁。"""
    a, b = left.meta, right.meta
    capital = decimal(a["initial_capital"], "initial_capital")
    for key in (
        "initial_capital",
        "currency",
        "time_basis",
        "parameters",
        "requested_start",
        "requested_end",
    ):
        if a[key] != b[key]:
            raise ValueError("跨引擎冻结条件不同：" + key)
    if stage == "A" and (
        not a["cost_model"].get("ohlc_sha256")
        or a["cost_model"].get("ohlc_sha256") != b["cost_model"].get("ohlc_sha256")
    ):
        raise ValueError("受控基准必须声明相同冻结 OHLC 摘要")
    ta, tb = (
        left.trades.to_dict(orient="records"),
        right.trades.to_dict(orient="records"),
    )
    delta = sum((amount(row, "net_pnl") for row in tb), Decimal(0)) - sum(
        (amount(row, "net_pnl") for row in ta), Decimal(0)
    )
    failures = []
    report = {
        "stage": stage,
        "engines": [a["engine_id"], b["engine_id"]],
        "trade_counts": [len(ta), len(tb)],
        "delta_net_pnl": str(delta),
    }
    if stage == "A":
        zero_costs = (
            "commission",
            "fees",
            "financing",
            "slippage",
            "other_cash_adjustment",
        )
        if any(amount(row, key) != 0 for row in ta + tb for key in zero_costs):
            failures.append("阶段 A 要求各项摩擦均为明确零值")
        if len(ta) != len(tb):
            failures.append("成交笔数不同")
        max_price = max_pnl = Decimal(0)
        clock = a["time_basis"]
        for x, y in zip(ta, tb):
            if any(x[key] != y[key] for key in ("symbol", "side", "quantity")):
                failures.append("成交方向、品种或数量不同")
            for field in ("entry_time", "exit_time"):
                shift = (
                    timestamp(y[field], clock, field)
                    - timestamp(x[field], clock, field)
                ).total_seconds()
                if shift != timestamp_offset_seconds:
                    failures.append("开平仓时刻不同")
            for field in ("entry_price", "exit_price"):
                max_price = max(max_price, abs(amount(y, field) - amount(x, field)))
            max_pnl = max(
                max_pnl,
                abs(amount(y, "gross_pnl") - amount(x, "gross_pnl"))
                / max(abs(amount(x, "gross_pnl")), Decimal(1)),
            )
        ending = abs(delta) / capital
        if (
            max_price > tick_size
            or max_pnl >= Decimal("1e-4")
            or ending >= Decimal("1e-4")
        ):
            failures.append("成交价格、毛盈亏或期末净值超过阈值")
        report.update(
            max_price_difference=str(max_price),
            max_trade_pnl_relative_error=str(max_pnl),
            ending_relative_error=str(ending),
            timestamp_offset_seconds=timestamp_offset_seconds,
        )
    else:
        if baseline is None or compare(*baseline, stage="A")["status"] != "verified":
            raise ValueError("阶段 B 须先提供通过阶段 A 的两份零摩擦基准包")
        if [item.meta["engine_id"] for item in baseline] != [
            a["engine_id"],
            b["engine_id"],
        ]:
            raise ValueError("阶段 B 与零摩擦基准的引擎身份不同")
        if not all(meta["cost_model"].get("friction_sources") for meta in (a, b)):
            failures.append("摩擦归因缺少行情、成交或费用来源")

        def identity(row):
            """信号生命周期唯一键保留真实时钟，不按行号猜配。"""
            return tuple(
                row[key] for key in ("symbol", "side", "entry_time", "exit_time")
            )

        maps = [{identity(row): row for row in rows} for rows in (ta, tb)]
        if any(len(values) != len(rows) for values, rows in zip(maps, (ta, tb))):
            raise ValueError("信号生命周期重复，须先按明确身份聚合")
        signal = price = explicit = Decimal(0)
        for key in maps[0].keys() | maps[1].keys():
            x, y = maps[0].get(key), maps[1].get(key)
            if x is None or y is None:
                signal += (amount(y, "gross_pnl") if y else Decimal(0)) - (
                    amount(x, "gross_pnl") if x else Decimal(0)
                )
                continue
            size_a = decimal(a["cost_model"].get("contract_size"), "contract_size")
            size_b = decimal(b["cost_model"].get("contract_size"), "contract_size")
            qa, qb = amount(x, "quantity"), amount(y, "quantity")
            direction = Decimal(1) if x["side"] == "long" else Decimal(-1)
            move_a = amount(x, "exit_price") - amount(x, "entry_price")
            move_b = amount(y, "exit_price") - amount(y, "entry_price")
            signal += direction * move_a * (qb - qa) * size_a
            price += direction * (move_b - move_a) * qb * size_a
            if size_a != size_b:
                failures.append("合约乘数不一致")
        for sign, rows in ((-1, ta), (1, tb)):
            explicit += sign * sum(
                (
                    -amount(row, "commission")
                    - amount(row, "fees")
                    + amount(row, "financing")
                    + amount(row, "other_cash_adjustment")
                    for row in rows
                ),
                Decimal(0),
            )
        residual = delta - signal - price - explicit
        ratio = abs(residual) / capital
        if ratio >= Decimal("0.0005"):
            failures.append("未解释残差达到初始资金的 0.05%")
        report.update(
            decomposition={
                "signal": str(signal),
                "execution_price": str(price),
                "explicit_costs": str(explicit),
                "unexplained_residual": str(residual),
            },
            unexplained_relative_error=str(ratio),
            friction_sources=[
                a["cost_model"].get("friction_sources"),
                b["cost_model"].get("friction_sources"),
            ],
        )
    report.update(
        status="rejected" if failures else "verified", failures=sorted(set(failures))
    )
    return report


def main():
    """独立运行，任何差异超阈值均以退出码 2 拒收。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left")
    parser.add_argument("right")
    parser.add_argument("--baseline-left")
    parser.add_argument("--baseline-right")
    parser.add_argument("--stage", choices=["A", "B"], default="A")
    parser.add_argument("--tick-size", type=Decimal, default=Decimal("0.01"))
    parser.add_argument("--timestamp-offset-seconds", type=int, default=0)
    args = parser.parse_args()
    try:
        result = compare(
            verify_external_bundle(args.left),
            verify_external_bundle(args.right),
            stage=args.stage,
            tick_size=args.tick_size,
            timestamp_offset_seconds=args.timestamp_offset_seconds,
            baseline=(
                verify_external_bundle(args.baseline_left),
                verify_external_bundle(args.baseline_right),
            )
            if args.baseline_left and args.baseline_right
            else None,
        )
    except (BundleValidationError, ValueError, OSError) as error:
        print(
            json.dumps({"status": "rejected", "reason": str(error)}, ensure_ascii=False)
        )
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "verified" else 2


if __name__ == "__main__":
    sys.exit(main())
