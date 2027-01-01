"""从空目录运行公开双端案例和账户交接案例。仅连接隔离撮合，使用正式命令行核对每一步。"""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path

from qrs.execution.contracts import Context, Fee, Fill, Report
from qrs.execution.journal import Journal, as_bytes
from qrs.workspace import initialize_workspace

START = datetime(2025, 1, 6, 15, tzinfo=UTC)
FIRST = "protected_equity"
SECOND = "second_equity"


def observation(n, signal=None, symbols=("XYZ",)):
    """每次买一和卖一各一股，新报价才能补充可用深度。"""
    at = START + timedelta(seconds=n)
    row = dict(
        at=at,
        quotes=[
            dict(
                symbol=s, bid=99, ask=100, bid_at=at, ask_at=at, bid_size=1, ask_size=1
            )
            for s in symbols
        ],
    )
    if signal:
        row["input"] = dict(
            event_id=f"test{n}",
            decision=dict(available_at=at, features=dict(signal=signal)),
        )
    return row


def exit_one(ref, symbol, second):
    """明确指定每份人工退出意图的限价、数量与期限。"""
    at = START + timedelta(seconds=second)
    return dict(
        client_order_id=ref,
        symbol=symbol,
        side="sell",
        quantity=1,
        limit_price=99,
        effective_at=at,
        expires_at=at + timedelta(seconds=15),
    )


class Case:
    """每个例子使用独立账户、主机登记、发布、撮合库、进程及证据目录。"""

    def __init__(self, root, *, prepared=False):
        """默认从空目录准备合成输入。其他示例可传入自身刚初始化的隔离工作区。"""
        if prepared:
            if not (root / "qrs-workspace.json").is_file():
                raise ValueError("示例工作区缺少登记描述")
            if (root / "storage/execution").exists() or (
                root / "receipts.jsonl"
            ).exists():
                raise FileExistsError("示例工作区已有账户记录")
        elif root.exists():
            raise FileExistsError(root)
        self.root = root
        self.env = {
            k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "TZ", "HOME"}
        }
        self.env.update(
            QRS_WORKSPACE=str(root),
            QRS_STORAGE_ROOT=str(root / "storage"),
            QRS_RUNTIME_ROOT=str(root / ".runtime"),
        )
        self.account = secrets.token_hex(10)
        self.entry = [str(Path(sys.executable).with_name("qrs")), "execution"]
        self.proc = None
        self.actions = []
        self.version = None
        if prepared:
            return
        initialize_workspace(root)
        src = "strategies/equity.py"
        shutil.copyfile(Path(__file__).with_name("strategy.py"), root / src)
        self.save(
            "qrs-workspace.json",
            dict(
                schema_version="1.0",
                entries=dict(
                    strategy={
                        FIRST: dict(source=src),
                        SECOND: dict(source=src, factory="alternate"),
                    }
                ),
            ),
        )

    def save(self, name, payload):
        """保留可逐项审阅的输入和结果。"""
        p = self.root / name
        p.write_bytes(as_bytes(payload))
        return p

    def call(self, cmd, *args, bound=True):
        """每次都从显式目录、发布摘要、隔离根解析。"""
        values = ([self.version, self.version.name] if bound else []) + list(args)
        argv = [*self.entry, cmd, *map(str, values), "--sandbox", str(self.root)]
        options = dict(cwd=self.root, env=self.env)
        if cmd == "start":
            self.proc = subprocess.Popen(argv, **options, stdout=subprocess.PIPE)
            data = json.loads(self.proc.stdout.readline())
            assert data["pid"] == self.proc.pid and data["release"] == self.version.name
        else:
            data = json.loads(subprocess.check_output(argv, **options, timeout=60))
        self.actions.append([cmd, argv[3:], data])
        with (self.root / "receipts.jsonl").open("ab") as log:
            log.write(as_bytes(self.actions[-1]) + b"\n")
        return data

    def freeze(
        self,
        name,
        owner=FIRST,
        day=0,
        symbol="XYZ",
        *,
        snapshot_first=False,
        allow_stop_raise=False,
    ):
        """换策略只修改归属与参数，跨日单独更换窗口和输入，平台与撮合库保持一致。"""
        at = START + timedelta(days=day)
        s = dict(
            broker="paper_sim",
            environment="paper",
            account=self.account,
            strategy=owner,
            symbols=["XYZ", "ABC"],
            session="simulation",
            start=at,
            stop_entry=at + timedelta(hours=1),
            exit_only=at + timedelta(hours=2),
            end=at + timedelta(hours=3),
            max_order=1000,
            max_fraction=".1",
            daily_buy=1000,
            max_shares=10,
            max_working=8,
            max_age=10,
            fee_reserve=1,
            protection="required",
            allow_stop_raise=allow_stop_raise,
            protect_seconds=45,
            send_seconds=30,
        )
        file = self.save(
            name + ".json",
            dict(
                name=name,
                scope=s,
                simulation=dict(cash=10000, fee=".01", snapshot_first=snapshot_first),
                parameters=dict(symbol=symbol, units=2 if owner == FIRST else 1),
            ),
        )
        proof = self.call("inspect", file, bound=False)["resources"]
        assert proof["notifications"] == "disabled"
        assert all(
            Path(proof[k]).is_relative_to(self.root)
            for k in ("registration", "ledger", "lock", "quota", "workspace", "venue")
        )
        self.call("register", file, bound=False)
        result = self.call("freeze", file, bound=False)
        path = Path(result["directory"])
        assert path.name == result["sha256"] and result["resources"] == proof
        return path

    def ready(self):
        """核实实际服务进程、已载入版本和当前归属的回调水位。"""
        until = time.monotonic() + 45
        while time.monotonic() < until:
            assert self.proc.poll() is None
            row = self.call("status")
            assert row["pid"] == self.proc.pid and row["release"] == self.version.name
            flow = row["feedback"].get(row["strategy"])
            if (
                row["ready"]
                and not row["busy"]
                and (row["paused"] or flow and flow["total"] == flow["consumed"])
            ):
                self.state = row
                return row
            time.sleep(0.05)
        raise TimeoutError(row)

    def start(self, mode="claim"):
        """首次建立或受控恢复，在收到准确身份前不提交指令。"""
        self.call("start", mode)
        return self.ready()

    def change(self, *args):
        """每次人工授权都携带刚核实的限制修订。"""
        self.call("control", self.state["revision"], "isolated-case", *args)
        return self.ready()

    def switch(self, target):
        """同一进程换策略。新策略重新申请普通交易权限。"""
        self.call("switch", self.state["revision"], target.name)
        self.version = target
        row = self.ready()
        assert row["mode"] == "HALTED" and row["paused"]
        return row

    def feed(self, frame):
        """从命令行提交显式时点，留存账户确认和策略消费后的两个视图。"""
        path = self.save(f"frame-{len(self.actions)}.json", frame)
        self.call("feed", path)
        return self.ready()

    def finish(self):
        """先确认没有余仓和在途，再确认账本与停机前一致。"""
        row = self.change("--mode", "HALTED", "--paused")
        assert not row["positions"] and not row["pending"] and not row["proposals"]
        self.call("shutdown")
        assert self.proc.wait(timeout=15) == 0
        end = self.call("status", "--offline")
        proof = self.call("audit", "--details")
        assert proof["snapshot"] == end
        assert not proof["protection"]["still_open"]
        assert len(proof["executions"]) == end["fills"]
        assert all(o["settled"] for o in proof["tickets"].values())
        assert all(f["fee"] for f in proof["executions"].values())
        assert sum("t4" in a for a in proof["attempts"].values()) == end["written"]
        for key in (
            "positions",
            "cash",
            "fills",
            "fees",
            "written",
            "feedback",
            "holdings",
            "budget",
        ):
            assert row[key] == end[key], key
        return end


def values(row):
    """可手算的独立预期，金额按十进制比较。"""
    return (
        Decimal(row["cash"]),
        Decimal(row["budget"]["reserved"]),
        row["positions"].get("XYZ", 0),
        sum(p["confirmed"] for p in row["holdings"]),
    )


def compare_callbacks(c, events, replay):
    """按业务引用配对原票和逐笔。首个差异保留两端完整输入、状态及撮合依据。"""
    manifest = json.loads((c.version / "release.json").read_bytes())
    path = Path(manifest["resources"]["ledger"])
    assert path.is_relative_to(c.root)
    with closing(Journal(path, readonly=True)) as db:
        observed = [
            d
            for batch in db.read()
            for k, d in batch["events"]
            if k == "checkpoint" and d["evidence"]
        ]
    contracts = dict(Context=Context, Report=Report, Fill=Fill, Fee=Fee)
    tickets, trades, by_ref = {}, {}, {}

    def translate(payload):
        """只替换已核实的一一对应编号，保留完整金额、时间和保护条款。"""
        if isinstance(payload, list):
            return [translate(v) for v in payload]
        if not isinstance(payload, dict):
            return payload
        result = {k: translate(v) for k, v in payload.items()}
        if "ticket" in result:
            result["ticket"] = tickets[result["ticket"]]
        if "entry_id" in result:
            result["entry_id"] = trades[result["entry_id"]]
        return result

    def orders(rows):
        """原票金额按十进制值核实，100.00 与 100.0 对应同一价格。"""
        return [Report.model_validate(x) for x in rows]

    for i, (h, seen, r) in enumerate(zip_longest(events, observed, replay["events"])):
        try:
            assert h is not None and seen is not None and r is not None
            e = seen["evidence"]
            assert seen["release"] == c.version.name
            assert h["at"] == e["at"]
            assert h["kind"] == e["kind"] == r["kind"]
            assert h["actions"] == e["actions"] == r["actions"]
            assert h["cursor"] == seen["cursor"] == r["cursor"]
            assert seen["state"] == r["state"]
            a, b = h["payload"], e["payload"]
            if h["kind"] in {"Report", "Fill"}:
                pair = a["ticket"], b["ticket"]
                assert by_ref.setdefault(a["ref"], pair) == pair
                assert tickets.setdefault(a["ticket"], b["ticket"]) == b["ticket"]
                assert len(by_ref) == len(tickets) == len(set(tickets.values()))
            if h["kind"] == "Fill":
                assert (
                    a["entry_id"] not in trades and b["entry_id"] not in trades.values()
                )
                trades[a["entry_id"]] = b["entry_id"]
            fact = contracts[h["kind"]]
            assert fact.model_validate(translate(a)) == fact.model_validate(b)
            left, right = h["state"].copy(), r["state"].copy()
            assert orders(translate(left.pop("orders"))) == orders(right.pop("orders"))
            assert left == right
        except (AssertionError, KeyError, ValueError):
            c.save(
                "difference.json",
                dict(
                    index=i,
                    history=h,
                    actual=seen,
                    replay=r,
                    simulation=manifest["plan"]["simulation"],
                ),
            )
            raise
    c.save("pairs.json", dict(by_ref=by_ref, trades=trades, events=len(observed)))


def paired(c, frames):
    """将一份输入分别交给历史引擎和常驻账户，再用实际反馈复算。"""
    path = c.root / "events.jsonl"
    path.write_bytes(b"".join(as_bytes(row) + b"\n" for row in frames))
    h = c.call("history", path)
    assert h["engine"] == "BacktestingEngine"
    c.start()
    c.change("--mode", "ACTIVE", "--no-paused")
    online = [c.feed(frame) for frame in frames]
    c.finish()
    replay = c.call("replay")
    return online, h["frames"], replay


def parity(c, *, snapshot_first=False):
    """分别对照手算结果、两套独立撮合和按固定反馈驱动的原生回调。"""
    c.version = c.freeze("parity", snapshot_first=snapshot_first)
    signals = ("buy", None, "close", "sell", None, None, "hold")
    if snapshot_first:
        signals = ("buy", None, "add", None, "hold")
    frames = [observation(i, s) for i, s in enumerate(signals, 1)]
    if snapshot_first:
        frames[3]["quotes"][0].update(bid=88, ask=89, bid_size=2)
    online, historic, replay = paired(c, frames)
    expected = [
        ("10000", 201, 0, 0),
        ("9899.99", 101, 1, 1),
        ("9799.98", 0, 2, 2),
        ("9799.98", 0, 2, 0),
        ("9898.97", 0, 1, 0),
        ("9997.96", 0, 0, 0),
        ("9997.96", 0, 0, 0),
    ]
    if snapshot_first:
        expected = expected[:3] + [("9975.96", 0, 0, 0)] * 2
        proof = c.call("audit", "--details")
        attempts = list(proof["attempts"].values())
        assert [r["written"] for r in online] == [1, 2, 3, 3, 3]
        assert (
            sum(
                a["result"] == "withdraw" and a["command"]["source"] == "strategy"
                for a in attempts
            )
            == 1
        )
        assert proof["protection"]["resolved_late"] == 0
        (stop,) = [
            ticket
            for ticket in proof["tickets"].values()
            if ticket["terms"][0]["kind"] == "stop"
        ]
        assert stop["booked"] == 2 and [r["quantity"] for r in stop["terms"]] == [1, 2]
    # 成交时扣买款及实际费用，当日的卖出本金留到下一交易日。
    settled = ["10000", "9899.99", "9799.98"]
    if snapshot_first:
        settled.extend([None, "9799.96"])
    else:
        settled.extend(["9799.98", "9799.97", "9799.96", "9799.96"])
    events = []
    for i, (left, row, want) in enumerate(zip(online, historic, expected, strict=True)):
        right = row["account"]
        for view in (left, right):
            assert view["matched"] == (not snapshot_first or i != 3)
            assert view["settled"] == settled[i], (i, view["settled"], settled[i])
            assert view["mode"] == ("HALTED" if snapshot_first and i else "ACTIVE")
            assert values(view) == (Decimal(want[0]), *want[1:]), (
                i,
                view,
                want,
            )
        for key in (
            "positions",
            "feedback",
            "holdings",
            "fills",
            "fees",
            "unpriced_fees",
            "budget",
            "proposals",
        ):
            assert left[key] == right[key], (i, frames[i], key, left[key], right[key])
        events.extend(row["events"])
    compare_callbacks(c, events, replay)
    if snapshot_first:
        assert replay["counts"] == dict(Context=3, Report=7, Fill=3, Fee=3)
    else:
        assert replay["counts"] == dict(Context=4, Report=9, Fill=4, Fee=4)
    return dict(frames=len(frames), callbacks=len(events), cash=online[-1]["cash"])


def trigger(c, *, allow):
    """两端只按已获准的价位触发。先成交一股，报价反弹后仍用原票完成卖出。"""
    c.version = c.freeze("trigger", allow_stop_raise=allow)
    signals = ("buy", None, None, "hold", "raise", None, None, None, None, None, "hold")
    frames = [observation(i, s) for i, s in enumerate(signals, 1)]
    frames[3]["quotes"][0].update(bid="95.01")
    frames[4]["input"]["decision"]["features"]["price"] = "98.00"
    frames[5]["quotes"][0].update(bid="98.01")
    frames[6]["quotes"][0].update(bid="98.00", ask=101)
    frames[7]["quotes"][0].update(bid="98.50")
    frames[8]["quotes"][0].update(bid="95.00", ask=101)
    frames[9]["quotes"][0].update(bid="95.50")
    online, historic, replay = paired(c, frames)
    events = []
    # 相同输入只改变原授权。触发后的第一笔用一股深度，余仓须在下一帧完成。
    tail = (
        [(1, "9897.97")] + [(0, "9996.46")] * 4
        if allow
        else [(2, "9799.98")] * 2 + [(1, "9894.97")] + [(0, "9990.46")] * 2
    )
    expected = [(0, "10000"), (1, "9899.99")] + [(2, "9799.98")] * 4 + tail
    for left, right, (qty, cash) in zip(online, historic, expected, strict=True):
        for view in (left, right["account"]):
            assert view["matched"] and view["positions"].get("XYZ", 0) == qty
            assert Decimal(view["cash"]) == Decimal(cash)
        events.extend(right["events"])
    compare_callbacks(c, events, replay)
    tickets = c.call("audit", "--details")["tickets"].values()
    (stop,) = [t for t in tickets if t["terms"][0]["kind"] == "stop"]
    terms = [(1, 95), (2, 95)] + ([(2, 98)] if allow else [])
    assert [(r["quantity"], Decimal(r["price"])) for r in stop["terms"]] == terms
    assert online[-1]["written"] == 3 + int(allow)
    assert stop["booked"] == 2 and replay["counts"]["Fill"] == 4
    return dict(frames=len(frames), callbacks=len(events), cash=online[-1]["cash"])


def main():
    """只创建本次样本的隔离目录。异常收尾只停止本进程新建的模拟服务。"""
    if not __debug__:
        raise RuntimeError("此核验要求启用断言")
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("output", type=Path)
    cases = ("parity", "continuity", "snapshot", "trigger", "fixed")
    options.add_argument("--case", choices=(*cases, "all"), default="all")
    args = options.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True)
    results = {}
    for name in cases:
        if args.case not in ("all", name):
            continue
        case = Case(out / name)
        try:
            if name in ("parity", "snapshot"):
                results[name] = parity(case, snapshot_first=name == "snapshot")
            elif name in ("trigger", "fixed"):
                results[name] = trigger(case, allow=name == "trigger")
            else:
                from continuity import continuity

                results[name] = continuity(case)
            case.save("verified.json", results[name])
            print(name, results[name], flush=True)
        finally:
            if case.proc and case.proc.poll() is None:
                case.proc.terminate()
                case.proc.wait(timeout=15)
    (out / "verified.json").write_bytes(as_bytes(results))


if __name__ == "__main__":
    main()
