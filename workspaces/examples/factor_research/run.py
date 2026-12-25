"""在空白工作区用公开合成中美日线完成登记、计算、数值发布和再次评价。

用法：python workspaces/examples/factor_research/run.py --workspace /empty/path。
需要已安装 qrs 及其研究依赖；不访问网络，不依赖个人工作区。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from qrs.cli.output import failure_summary
from qrs.data.assets.feeds import DataFeedDefinition
from qrs.io import write_json, write_yaml


def cli(command, environment, *arguments):
    """只调用正式CLI，提取失败阶段和日志位置，不制造成功结果。"""
    result = subprocess.run(
        [command, *arguments], env=environment, capture_output=True, text=True
    )
    if result.returncode:
        root = Path(environment.get("QRS_WORKSPACE", "."))
        raise RuntimeError(
            failure_summary(result.stdout, result.stderr, root, result.returncode)
        )
    return json.loads(result.stdout)


def run(workspace: Path, command: str):
    """发布两种市场样本，验证更换标签后复用的原始值完全相同。"""
    if workspace.exists() and any(workspace.iterdir()):
        raise ValueError("示例要求空白工作区，避免改变既有事实")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "QRS_WORKSPACE",
            "QRS_STORAGE_ROOT",
            "QRS_PROJECT_ROOT",
            "QRS_RUNTIME_ROOT",
        }
    }
    cli(command, environment, "init", "--dir", str(workspace))
    environment["QRS_WORKSPACE"] = str(workspace)
    output = workspace / "research/public-input-example"
    output.mkdir(parents=True)
    receipts = []
    markets = [
        ("cn", "XSHG", "Asia/Shanghai", "CNY", "none", ["000001.SSE"]),
        (
            "us",
            "XNYS",
            "America/New_York",
            "USD",
            "total_return",
            ["SYN_A", "SYN_B", "SYN_C", "SYN_D"],
        ),
    ]
    for market, calendar_name, timezone, currency, adjustment, symbols in markets:
        definition = DataFeedDefinition(
            feed_id=f"sample.{market}_bars.1d",
            name=f"公开合成{market}日线",
            provider="sample",
            topic=f"{market}_bars",
            data_kind="equity_bars",
            frequency="1d",
            price_adjustment=adjustment,
            time_basis="session_close",
            calendar=calendar_name,
            timezone=timezone,
            currency=currency,
        )
        write_json(
            workspace / "configs/data/feeds" / f"{definition.feed_id}.json",
            definition.model_dump(mode="json"),
        )
        calendar = xcals.get_calendar(
            calendar_name, start="2025-01-02", end="2025-02-01"
        )
        days = calendar.sessions_in_range("2025-01-02", "2025-01-24")
        tables = []
        for position, symbol in enumerate(symbols):
            base = 100 + np.arange(len(days)) * (position + 1) * 0.4
            close = base + np.sin(np.arange(len(days)) * 1.7) * 2
            opening = close + 1.3
            frame = pd.DataFrame(
                {
                    "symbol": symbol,
                    "date": days.strftime("%Y-%m-%d"),
                    "timestamp": [calendar.session_close(day) for day in days],
                    "available_at": pd.Timestamp("2026-12-11T00:00:00Z"),
                    "open": opening,
                    "high": opening + 2,
                    "low": close - 2,
                    "close": close,
                    "volume": 1000.0,
                }
            )
            if adjustment == "total_return":
                for field in ("open", "high", "low", "close"):
                    frame["raw_" + field] = frame[field]
                frame["adjclose"] = frame.close
            tables.append(frame)
        batch, contract = (
            output / f"{market}.parquet",
            output / f"{market}-contract.json",
        )
        pd.concat(tables, ignore_index=True).to_parquet(batch, index=False)
        write_json(contract, definition.contract())
        merged = cli(
            command,
            environment,
            "data",
            "merge",
            definition.feed_id,
            "--batch",
            str(batch),
            "--contract",
            str(contract),
            "--eligibility",
            "research",
        )
        config = {
            "name": f"公开{market}事件研究",
            "mode": "research",
            "hypothesis": "用合成数据核对事件标签和数值复用合同",
            "description": "合成数据只用于程序验收，不能作为市场有效性证据。",
            "data": {
                "feed_id": definition.feed_id,
                "revision": merged["revision"],
                "symbols": symbols,
                "start": "2025-01-02",
                "end_exclusive": "2025-01-25",
                "price_adjustment": adjustment,
                "instrument_mapping_revision": None,
                "survivorship_bias": "fixed_scope",
                "availability_policy": "session_close",
            },
            "factor_research": {
                "factors": [
                    {
                        "factor_key": "breakout",
                        "factor_id": "first_breakout",
                        "parameters": {"lookback": 2},
                    }
                ],
                "evaluation": {
                    "schema_version": "3.0",
                    "labels": [
                        {
                            "label_key": "open_close",
                            "entry_price": "next_open",
                            "exit_price": "close",
                            "horizon": 1,
                            "price_adjustment": adjustment,
                        }
                    ],
                    "analyses": [
                        {
                            "kind": "event_path",
                            "output_keys": ["breakout"],
                            "label_keys": ["open_close"],
                            "min_events": 0,
                        }
                    ],
                },
            },
        }
        path = output / f"{market}-compute.yaml"
        write_yaml(path, config)
        registered = cli(command, environment, "experiment", "register", str(path))
        executed = cli(
            command, environment, "experiment", "run", registered["experiment_id"]
        )
        run_id = executed[0]["run_id"]
        published = cli(
            command,
            environment,
            "data",
            "publish-factor-values",
            run_id,
            "breakout",
            f"sample-{market}-breakout",
        )
        config["name"] += "数值复用"
        config["factor_research"]["factors"][0]["values_ref"] = published
        config["factor_research"]["evaluation"]["labels"][0]["horizon"] = 2
        path = output / f"{market}-reuse.yaml"
        write_yaml(path, config)
        reused = cli(command, environment, "experiment", "register", str(path))
        rerun = cli(command, environment, "experiment", "run", reused["experiment_id"])
        raw_view = cli(
            command,
            environment,
            "factor",
            "show-run",
            run_id,
            "--view",
            "values",
            "--output-key",
            "breakout",
            "--stage",
            "raw",
        )
        shared_view = cli(
            command,
            environment,
            "factor",
            "show-run",
            rerun[0]["run_id"],
            "--view",
            "values",
            "--output-key",
            "breakout",
            "--stage",
            "raw",
        )
        raw, shared = (
            pd.DataFrame(raw_view["values"]),
            pd.DataFrame(shared_view["values"]),
        )
        columns = [
            "date",
            "instrument_id",
            "value",
            "status",
            "available_at",
            "decision_at",
        ]
        pd.testing.assert_frame_equal(
            raw.loc[raw.stage.eq("raw"), columns].reset_index(drop=True),
            shared.loc[shared.stage.eq("raw"), columns].reset_index(drop=True),
        )
        receipts.append(
            {
                "market": market,
                "experiment_id": registered["experiment_id"],
                "run_id": run_id,
                "values_ref": published,
                "reuse_experiment_id": reused["experiment_id"],
                "reuse_run_id": rerun[0]["run_id"],
                "raw_values_equal": True,
            }
        )
    write_json(output / "receipt.json", receipts)
    return receipts


def main():
    """解析独立目录和已安装命令位置。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument(
        "--qrs",
        default=str(Path(sys.executable).with_name("qrs")),
    )
    args = parser.parse_args()
    print(
        json.dumps(
            run(args.workspace.resolve(), args.qrs), ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    main()
