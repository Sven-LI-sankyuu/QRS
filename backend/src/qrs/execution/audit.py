"""只读账户验收。按实际写出、原票、逐笔及已提交的策略回执配对，缺失的时间保持未知。"""

from collections import Counter, defaultdict
from datetime import datetime
from math import ceil

from .journal import Journal
from .ledger import Ledger
from .query import view


def ms(start, end):
    """只换算同一次开机、次序可验证的单调时钟读数。"""
    if start is None or end is None or start > end:
        return None
    return (end - start) / 1e6


def distribution(values):
    """最近秩分位，始终保留最慢值和缺证数量。"""
    known = sorted(v for v in values if v is not None)
    result = dict(count=len(known), unverified=len(values) - len(known))
    if known:
        for label, p in (("p50", 0.5), ("p99", 0.99), ("max", 1)):
            result[label] = known[ceil(len(known) * p) - 1]
    return result


def gap_times(rows):
    """业务时间和单调计时分别保留缺证数，未结区间也参与核对。"""
    return {
        field: distribution([row.get(field) for row in rows])
        for field in ("elapsed_s", "ms")
    }


def totals(rows):
    """实际送出、明确未发、写出不明和结果未明分别统计。"""
    sent = [r for r in rows if "t4" in r]
    blocked = sum(r["result"] in {"withdraw", "unwritten", "waiting"} for r in rows)
    return dict(
        total=len(rows),
        written=len(sent),
        unwritten=blocked,
        wire_unverified=len(rows) - len(sent) - blocked,
        unresolved=sum(r["result"] == "unknown" for r in rows),
        outcomes=Counter(r["result"] for r in rows),
        late=sum(r["late"] for r in rows),
        ms={
            k: distribution([r["ms"].get(k) for r in sent])
            for k in (
                "ready_to_write",
                "start_to_write",
                "demand_to_write",
                "commit_to_write",
                "request_to_connection",
                "connection_to_write",
                "write_to_receipt",
                "write_to_confirmation",
            )
        },
    )


class Audit(Ledger):
    """只观察已经过摘要核对的批次。报告中的未决动作由账户自己的原票归约核实。"""

    def __init__(self, store):
        """完整回放前只建立索引，禁止取得写权限。"""
        if not store.readonly:
            raise PermissionError("验收仅接收只读账本")
        self.actions = {}
        self.attempts = {}
        self.observations = {}
        self.trades = {}
        self.last_batch = []
        self.starts = []
        self.intervals = []
        self.open_intervals = {}
        super().__init__(store)

    def restore(self, batch):
        """仅下一个提交留下的证据可以证明上一批给出了提交回执。"""
        synced = batch.get("previous_committed_ns")
        if synced is not None:
            for row, key in self.last_batch:
                row[key] = synced
        self.last_batch.clear()
        super().restore(batch)

    def apply(self, kind, d):
        """先归约原件，再读取相应原票本次是否获得明确结果。"""
        super().apply(kind, d)
        match kind:
            case "evidence":
                self.starts.append(
                    dict(
                        at=self.at,
                        release=self.release,
                        operation=d["operation"],
                        pid=d.get("pid"),
                    )
                )
            case "sample" if "key" in d:
                key = (self.release, d["key"])
                if d.get("stage") == "demand":
                    self.observations[key] = dict(boot=self.boot, demand=d["demand"])
                elif d.get("stage") == "received" and key in self.observations:
                    self.observations[key]["received"] = d["ns"]
            case "checkpoint" if d.get("evidence"):
                ev = d["evidence"]
                if ev["kind"] == "Fill":
                    fill = self.trades[ev["payload"]["entry_id"]]
                    if self.boot == fill["boot"]:
                        fill["callback_ns"] = ev["received"]
                        self.last_batch.append((fill, "consumed_ns"))
                elif ev["kind"] == "Context":
                    obs = self.observations.get((self.release, d["input"]))
                    if obs and obs["boot"] == self.boot:
                        for order in ev["actions"]:
                            self.attempts[order["client_order_id"]] = obs
            case "proposal":
                self.attempts.setdefault(d["command"]["action"], {})["started"] = d[
                    "ns"
                ]
            case "intent" | "withdraw":
                c = d["command"]
                action = c["action"]
                attempt = self.attempts.pop(action, {})
                self.actions[action] = dict(
                    command=c,
                    boot=self.boot,
                    at=self.at,
                    t0=attempt.get("started", d.get("ns")),
                    demand=attempt.get("demand"),
                    result="withdraw" if kind == "withdraw" else "unknown",
                    reason=d.get("reason"),
                    late=self.at >= datetime.fromisoformat(c["expires_at"]),
                    ms={},
                )
            case "wire":
                action = self.actions[d["action"]]
                action.update(d)
                action["ms"].update(
                    ready_to_write=ms(d["ready"], d["t4"]),
                    start_to_write=ms(d["t0"], d["t4"]),
                    demand_to_write=ms(action["demand"], d["t4"]),
                    commit_to_write=ms(d["committed"], d["t4"]),
                )
            case "unwritten" | "refused" | "unknown":
                self.actions[d["action"]].update(result=kind, reason=d["reason"])
            case "observation" if "action" in d and "status" in d and "ns" in d:
                row = self.actions[d["action"]]
                row["receipt"] = d["status"]
                if self.boot == row["boot"]:
                    row["ms"]["write_to_receipt"] = ms(row.get("t4"), d["ns"])
                    if "request_ns" in d:
                        row["ms"]["request_to_connection"] = ms(
                            d["request_ns"], d["connected_ns"]
                        )
                        row["ms"]["connection_to_write"] = ms(
                            d["connected_ns"], row.get("t4")
                        )
            case "report":
                self._confirm(d)
            case "fill":
                f = self.fills[d["fact"]["entry_id"]]
                self.trades[f.entry_id] = dict(
                    boot=self.boot,
                    fact=f,
                    received=d.get("ns"),
                    release=self.release,
                    arrived_at=d.get("arrived") or self.at,
                )
                self.last_batch.append((self.trades[f.entry_id], "posted_ns"))
            case "gap" | "wait":
                self._protection(kind, d)

    def _confirm(self, d):
        """修改按当次动作、成交按原票匹配。一次受理后另存最终状态。"""
        r = d["fact"]
        o = self.orders[r["ref"]]
        if o.pending:
            return
        action = self.actions.get(o.terms[-1].action)
        if not action or action["result"] != "unknown":
            return
        action.update(result=r["state"], ticket=r["ticket"], confirmed_at=self.at)
        if self.boot == action["boot"]:
            action["ms"]["write_to_confirmation"] = ms(action.get("t4"), d.get("ns"))

    def _protection(self, kind, d):
        """从可信成交或失去覆盖开始计算，补量和换价期间保持相同起点。"""
        key = d["owner"], d["symbol"]
        item = self.open_intervals.get(key)
        if kind == "wait":
            if item:
                item["waits"].append(dict(at=self.at, reason=d["reason"]))
            return
        if d["qty"] and item is None:
            item = dict(
                owner=key[0],
                symbol=key[1],
                release=self.release,
                since=d["since"],
                deadline=d["deadline"],
                send_before=d["send_before"],
                boot=self.boot,
                start=d["ns"],
                waits=[],
                peak=d["qty"],
            )
            self.open_intervals[key] = item
            self.intervals.append(item)
        if item is None:
            raise ValueError("保护缺口缺少开始依据")
        item["peak"] = max(item["peak"], d["qty"])
        item["remaining"] = d["qty"]
        if not d["qty"]:
            item["closed_at"] = d["arrived"]
            item["outcome"] = "covered" if self.positions[key].qty else "flat"
            item["late"] = d["late"]
            item["elapsed_s"] = (
                datetime.fromisoformat(d["arrived"])
                - datetime.fromisoformat(item["since"])
            ).total_seconds()
            item["ms"] = (
                ms(item["start"], d["ns"]) if self.boot == item["boot"] else None
            )
            del self.open_intervals[key]

    def report(self, details):
        """原票按发布和来源分组。跨重启只报告同一次开机且有证据的耗时。"""

        def outcome(order):
            """待核时保留上一份回报供查阅，汇总按当前实际责任归类。"""
            if order.confirming:
                return "confirming"
            if order.aborted:
                return "unwritten"
            return order.report.state if order.report else "unknown"

        groups = defaultdict(lambda: defaultdict(list))
        for c in self.proposals.values():
            self.actions[c.action] = dict(
                command=c.model_dump(mode="json"),
                result="waiting",
                late=self.at >= c.expires_at,
                ms={},
            )
        for row in self.actions.values():
            c = row["command"]
            groups[c["release"]][c["source"]].append(row)
        timings = defaultdict(list)
        for entry, row in self.trades.items():
            fact = row["fact"]
            row["fee"] = self.fees.get(entry)
            original = self.actions.get(fact.ref)
            same = original and original["boot"] == row["boot"]
            row["ms"] = dict(
                write_to_fill=ms(original.get("t4"), row["received"]) if same else None,
                fill_to_ledger=ms(row["received"], row.get("posted_ns")),
                fill_to_decision=ms(row["received"], row.get("callback_ns")),
                fill_to_consumed=ms(row["received"], row.get("consumed_ns")),
            )
            timings[row["release"]].append(row)
        # 止损终态和卖出明细可以同批到达。平仓耗时与补足保护的耗时分别统计。
        intervals = defaultdict(list)
        for item in self.intervals:
            intervals[item.get("outcome", "open")].append(item)
        result = dict(
            snapshot=view(self),
            account_fees={
                k: fee
                for k, fee in (self.account_fees or {}).items()
                if k not in self.opening_fees
            },
            lifecycle=self.starts,
            actions={
                release: {source: totals(rows) for source, rows in sources.items()}
                for release, sources in groups.items()
            },
            orders=Counter(outcome(o) for o in self.orders.values()),
            fills={
                release: {
                    k: distribution([r["ms"][k] for r in rows]) for k in rows[0]["ms"]
                }
                for release, rows in timings.items()
            },
            protection=dict(
                total=len(self.intervals),
                still_open=len(self.open_intervals),
                uncovered=sum(r["remaining"] for r in self.open_intervals.values()),
                resolved_late=sum(bool(row.get("late")) for row in self.intervals),
                outcomes=Counter({k: len(rows) for k, rows in intervals.items()}),
                timing_by_outcome={k: gap_times(rows) for k, rows in intervals.items()},
                waits=Counter(
                    w["reason"] for row in self.intervals for w in row["waits"]
                ),
                **gap_times(self.intervals),
            ),
        )
        if details:
            result.update(
                attempts=self.actions,
                executions=self.trades,
                gaps=self.intervals,
                tickets={
                    key: dict(
                        owner=o.owner,
                        terms=o.terms,
                        latest=o.report,
                        ticket=o.ticket,
                        confirming=o.confirming,
                        settled=o.settled,
                        booked=o.filled,
                    )
                    for key, o in self.orders.items()
                },
            )
        return result


def review(path, *, details=False):
    """使用一次只读水位，交易进程和网关均可离线。"""
    store = Journal(path, readonly=True)
    try:
        return Audit(store).report(details)
    finally:
        store.close()
