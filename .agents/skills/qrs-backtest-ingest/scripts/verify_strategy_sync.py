"""沿策略目录、关联实验及运行的读取路径核对一次外部回测导入回执。"""

import argparse
import json
import math
import sys
from datetime import datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import urlopen


def require(condition, message):
    """把读取失败或数值差异报告为发布验收错误。"""
    if not condition:
        raise ValueError(message)


def same(actual, expected):
    """容许等价 JSON 浮点表示，保留零、空值与字符串的区别。"""
    if type(expected) in (int, float):
        return type(actual) in (int, float) and math.isclose(
            actual, expected, rel_tol=1e-12, abs_tol=1e-10
        )
    return actual == expected


def read_endpoint(site, path):
    """从用户提供的站点读取 JSON，登录页面和单页应用外壳会校验失败。"""
    with urlopen(site + path, timeout=45) as response:
        require(
            response.headers.get_content_type() == "application/json",
            "接口未返回 JSON，检查站点和访问权限",
        )
        return json.load(response)


def strategy_experiment(site, sid, eid):
    """沿实际站点的策略目录找到唯一归属，读回同一个实验详情。"""
    site = site.rstrip("/")
    address = urlsplit(site)
    require(
        address.scheme in {"http", "https"}
        and address.netloc
        and not (
            address.username
            or address.password
            or address.path
            or address.query
            or address.fragment
        ),
        "站点须提供浏览器使用的 HTTP(S) 源地址",
    )
    require(
        all(isinstance(value, str) and value for value in (sid, eid)),
        "缺少策略或实验编号",
    )
    strategy_path = "/strategies/" + quote(sid, safe="")
    experiment_path = "/experiments/" + quote(eid, safe="")
    catalog = read_endpoint(site, "/api/strategies")
    require(
        sum(row["strategy_id"] == sid for row in catalog) == 1,
        "使用者的策略目录缺少唯一匹配",
    )
    strategy = read_endpoint(site, "/api" + strategy_path)
    require(
        strategy["strategy_id"] == sid
        and sum(
            row["experiment_id"] == eid and row["strategy_id"] == sid
            for row in strategy["experiments"]
        )
        == 1,
        "策略详情缺少对应实验",
    )
    experiment = read_endpoint(site, "/api" + experiment_path)
    require(
        experiment["experiment_id"] == eid and experiment["strategy_id"] == sid,
        "实验详情的策略归属或编号不同",
    )
    return experiment, {
        "strategy_id": sid,
        "experiment_id": eid,
        "catalog_url": site + "/strategies",
        "strategy_url": site + strategy_path,
        "experiment_url": site + experiment_path,
    }


def verify_pending(site, receipt):
    """提交给引擎前，核对冻结摘要、登记时间及尚无运行的唯一参数组。"""
    require(
        receipt["registration_basis"] == "prospective_plan"
        and receipt["status"] == "registered",
        "需要尚待执行的事前登记回执",
    )
    experiment, identity = strategy_experiment(
        site, receipt["strategy_id"], receipt["experiment_id"]
    )
    data = experiment["data"]
    model = "mt5-model" if receipt["engine_id"] == "mt5" else "external-model"
    require(
        experiment["status"] == "registered"
        and data["source_id"] == "external_plan"
        and data["engine_id"] == receipt["engine_id"]
        and data["revision"] == receipt["plan_sha256"]
        and identity["experiment_id"] == "exp-external-plan-" + data["revision"]
        and experiment["code_revision"] == f"{model}:sha256:{receipt['model_sha256']}"
        and datetime.fromisoformat(experiment["created_at"].replace("Z", "+00:00"))
        == datetime.fromisoformat(receipt["created_at"].replace("Z", "+00:00")),
        "站点的待执行状态、登记时间、程序或冻结计划摘要与回执不同",
    )
    variants = experiment["variants"]
    parameters = json.dumps(
        experiment["strategy_parameters"],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    require(
        experiment["variant_count"] == len(variants) == 1
        and experiment["completed_variant_count"]
        == experiment["failed_variant_count"]
        == 0
        and variants[0]["parameters"] == experiment["strategy_parameters"]
        and sha256(parameters).hexdigest() == data["parameters_sha256"]
        and variants[0]["status"] == "registered"
        and variants[0]["result_run_id"] is None
        and variants[0]["executions"] == []
        and variants[0]["metrics"] is None,
        "已登记的实验须有一组冻结参数、零次执行和空的结果",
    )
    return {
        **identity,
        "status": "verified_pending",
        "created_at": receipt["created_at"],
        "plan_sha256": data["revision"],
        "executions": 0,
    }


def verify(site, meta, receipt, bundle_dir=None):
    """核对目录归属、冻结配置、核心结果与完整日终日期，返回可打开的地址。"""
    if bundle_dir is not None:
        from qrs.experiment.artifacts.validate_bundle import verify_external_bundle
        verified = verify_external_bundle(bundle_dir)
        require(
            verified.core_digest == receipt["core_digest"]
            and verified.content_digest == receipt["content_digest"],
            "包摘要与入库回执不同",
        )
    site = site.rstrip("/")
    sid, eid, rid = meta["strategy_id"], receipt["experiment_id"], receipt["run_id"]
    require(isinstance(rid, str) and rid, "缺少运行编号")
    run_path = "/api/runs/" + quote(rid, safe="")
    for key in (
        "engine_id",
        "native_run_id",
        "requested_start",
        "requested_end",
        "actual_start",
        "actual_end",
        "coverage_status",
        "evidence_tier",
    ):
        require(meta[key] == receipt[key], f"回执与包字段不匹配 {key}")
    require(
        meta["evidence_tier"] == "reconciled_daily_equity", "仅成交包仍待完整日终补录"
    )
    experiment, identity = strategy_experiment(site, sid, eid)
    run = read_endpoint(site, run_path)
    for view in (experiment, run):
        require(
            view["experiment_id"] == eid
            and view["strategy_id"] == sid
            and view["status"] == "completed",
            "详情中的身份或完成状态不匹配",
        )
    variants = [v for v in experiment["variants"] if v["result_run_id"] == rid]
    require(len(variants) == 1 and run["run_id"] == rid, "关联实验缺少回执指定的运行")
    require(
        run["resolved_config"]["strategy_parameters"] == meta["parameters"]
        and experiment["strategy_parameters"] == meta["parameters"],
        "冻结策略参数不一致",
    )
    actual = run["resolved_config"]
    display_warnings = []
    if meta["engine_id"] == "mt5":
        native = actual["mt5"]
        require(
            actual["data"]["source_id"] == "mt5"
            and str(native["native_run_id"]) == str(meta["native_run_id"])
            and native["tick_model"] == meta["cost_model"]["execution_model"]
            and native["currency"] == meta["currency"]
            and same(native["initial_deposit"], float(meta["initial_capital"]))
            and same(
                native["commission_per_lot"],
                float(meta["cost_model"]["commission_per_lot"]),
            ),
            "实际 MT5 运行、报价模式、资金或费用与标准包不同",
        )
        displayed = experiment.get("mt5")
        if displayed is None and experiment["data"]["source_id"] == "external_plan":
            display_warnings.append(
                {
                    "code": "mt5_experiment_details_unavailable",
                    "reason": "实验详情缺少实际 MT5 配置，页面未显示原生报价模型、盘中风险和日终仓位区。",
                }
            )
        else:
            require(
                isinstance(displayed, dict)
                and all(
                    key in displayed and same(displayed[key], native[key])
                    for key in (
                        "native_run_id",
                        "tick_model",
                        "initial_deposit",
                        "currency",
                        "commission_per_lot",
                    )
                ),
                "实验详情展示的 MT5 配置与实际运行不同",
            )
    else:
        require(
            actual["data"]["engine_id"] == meta["engine_id"]
            and actual["data"]["revision"] == receipt["core_digest"]
            and run["metrics"]["native_run_id"] == meta["native_run_id"],
            "实际外部执行引擎、原生运行或交易证据与标准包不同",
        )
    data = experiment["data"]
    end = datetime.fromisoformat(meta["requested_end"].replace("Z", "+00:00"))
    expected_end = end.date() + timedelta(days=end.time() != time())
    require(
        data["symbols"]
        == meta.get("symbols", meta.get("universe", [meta.get("symbol")]))
        and data["frequency"] == meta["timeframe"]
        and experiment["start"] == meta["requested_start"][:10]
        and experiment["end_exclusive"] == str(expected_end),
        "请求的品种、周期或窗口不一致",
    )
    metrics = receipt["metrics"]
    for key in (
        "total_net_pnl",
        "total_return",
        "completed_trade_count",
        "max_ddpercent",
    ):
        require(metrics.get(key) is not None, f"完整回执缺少核心指标 {key}")
    for key in (
        "total_net_pnl",
        "total_return",
        "completed_trade_count",
        "max_ddpercent",
        "total_trade_count",
        "annual_return",
        "sharpe_ratio",
        "sortino_ratio",
        "calmar_ratio",
        "benchmark_total_return_percent",
        "native_sharpe_ratio",
        "native_max_ddpercent",
    ):
        if key in metrics:
            require(
                all(
                    same(view.get(key), metrics[key])
                    for view in (run["metrics"], variants[0]["metrics"])
                ),
                f"策略关联实验的指标不一致 {key}",
            )
    require(
        receipt["sample_days"] == len(meta["expected_sessions"]), "日终样本数不一致"
    )
    equity = read_endpoint(site, run_path + "/equity?limit=50000")
    require(
        [row["date"][:10] for row in equity] == meta["expected_sessions"]
        and bool(equity)
        and same(equity[-1]["balance"], metrics["end_balance"])
        and same(min(row["ddpercent"] for row in equity), metrics["max_ddpercent"]),
        "可浏览的日终权益序列、期末资金或最大回撤与回执不一致",
    )
    if bundle_dir is not None:
        from pyarrow import parquet

        daily = parquet.read_table(
            Path(bundle_dir) / "daily_equity.parquet",
            columns=["session_date", "equity"],
        ).to_pylist()
        require(len(daily) == len(equity), "站点和标准包的权益行数不同")
        peak = float(meta["initial_capital"])
        for row, source in zip(equity, daily):
            level = float(source["equity"])
            peak = max(peak, level)
            require(
                row["date"][:10] == str(source["session_date"])
                and same(row["balance"], level)
                and same(row["ddpercent"], (level / peak - 1) * 100),
                f"该日日终权益或回撤与标准包不同 {source['session_date']}",
            )
    account = read_endpoint(
        site, "/api/experiments/" + quote(eid, safe="") + "/diagnostics?view=account"
    )
    require(
        account["summary"]["trading_days"] == receipt["sample_days"]
        and same(account["summary"]["ending_balance"], metrics["end_balance"]),
        "账户日数或期末权益不一致",
    )
    points = account["points"]
    capital = float(meta["initial_capital"])
    require(len(points) == len(equity), "页面绘图接口缺少日终时点")
    for point, day in zip(points, equity):
        require(
            point["date"][:10] == day["date"][:10]
            and abs(point["net_index"] - 100 * day["balance"] / capital) < 1e-9
            and abs(point["net_drawdown_percent"] - day["ddpercent"]) < 1e-9,
            "页面主图数值与日终权益不同",
        )
    compare = read_endpoint(
        site, "/api/results/compare?experiment_id=" + quote(eid, safe="")
    )["items"][0]["curve"]
    base = equity[0]["balance"]
    peak = base
    require(len(compare) == len(equity), "对比接口缺少日终时点")
    for point, day in zip(compare, equity):
        peak = max(peak, day["balance"])
        require(
            abs(point["cumulative_return_percent"] - (day["balance"] / base - 1) * 100)
            < 1e-9
            and abs(point["drawdown_percent"] - (day["balance"] / peak - 1) * 100)
            < 1e-9,
            "比较曲线未按共同起点归零定基",
        )
    return {
        "status": "verified_query_with_display_gap"
        if display_warnings
        else "verified_complete",
        **identity,
        "run_id": rid,
        "sample_days": receipt["sample_days"],
        "warnings": [item["code"] for item in receipt.get("warnings", [])],
        "display_warnings": display_warnings,
    }


def main():
    """从本机标准包及正式回执核对指定站点，失败返回 2，运行中不写平台数据。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True)
    phase = parser.add_mutually_exclusive_group(required=True)
    phase.add_argument("--bundle", type=Path, help="执行后用标准包逐项核对")
    phase.add_argument(
        "--pending", action="store_true", help="引擎执行前核对正式登记回执"
    )
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
        if args.pending:
            result = verify_pending(args.site, receipt)
        else:
            meta = json.loads(
                (args.bundle / "bundle_meta.json").read_text(encoding="utf-8")
            )
            result = verify(args.site, meta, receipt, args.bundle)
    except (ValueError, KeyError, TypeError, URLError, OSError) as error:
        print(f"策略目录同步验收失败：{error}", file=sys.stderr)
        return 2
    for warning in result.get("display_warnings", []):
        print(f"展示警告 {warning['code']}：{warning['reason']}", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
