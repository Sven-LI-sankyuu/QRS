"""冻结策略子进程和账户侧投递端。一次只投递一个有序回调，未持久确认前可以重放。"""

import os
from datetime import datetime
from pathlib import Path
from time import monotonic_ns

from .channel import close_child, receive, run_child, send
from .contracts import Context, Fee, Fill, MarketInput, OrderIntent, RaiseStop, Report
from .release import entry


class StrategyFault(Exception):
    """只有策略自身的连接、状态与动作错误可由重载策略恢复。"""


def load_rule(folder, plan):
    """按冻结登记身份、配置及具体策略的交易约束构造业务规则。"""
    definition, rule, params = entry(folder, "strategy", plan.scope.strategy)()
    if (
        definition.strategy_id != plan.scope.strategy
        or plan.scope.environment not in definition.compatibility.modes
    ):
        raise ValueError("工作区登记身份或运行模式不符")
    values = params.model_validate(plan.parameters)
    if validate := getattr(values, "validate_scope", None):
        validate(plan.scope)
    return rule(**values.model_dump())


def serve(sock, folder, plan, state):
    """策略只看到可知输入和自己的反馈。异常退出后由账户决定是否重建。"""
    from .native import Realtime

    rule = load_rule(folder, plan)
    clock = entry(folder, "hook", plan.hook)(rule) if plan.hook else None
    engine = Realtime(plan.scope, rule, state)
    coverage = None
    if plan.gateway and (request := getattr(rule, "market_requirements", None)):
        demand = request()
        try:
            coverage = plan.gateway.coverage(**demand)
        except ValueError as error:
            coverage = dict(
                error=str(error),
                required=demand,
                lines=plan.gateway.lines,
                bar_limit=plan.gateway.bar_limit,
                allocated=plan.gateway.bars,
            )
    send(
        sock,
        dict(
            pid=os.getpid(),
            release=folder.name,
            initial=engine.strategy.checkpoint(),
            rule=type(rule).__module__,
            clock=type(clock).__module__ if clock is not None else None,
            coverage=coverage,
        ),
    )
    if coverage and "error" in coverage:
        return
    while True:
        try:
            msg = receive(sock)
        except EOFError:
            return
        at = datetime.fromisoformat(msg["at"])
        if msg["kind"] == "poll":
            rows = clock.poll_inputs(at)
            if len(rows) > 1:
                raise ValueError("每次只交付一个实际时点")
            send(sock, dict(sample=rows[0] if rows else None))
            continue
        cls = {"Fill": Fill, "Report": Report, "Fee": Fee, "Context": Context}[
            msg["kind"]
        ]
        payload = cls.model_validate(msg["value"])
        start = monotonic_ns()
        checkpoint, actions = engine.dispatch(payload, at)
        send(
            sock,
            dict(state=checkpoint, actions=actions, start=start, done=monotonic_ns()),
        )


class Worker:
    """策略以独立进程执行，账户不在保护路径上等待它返回。"""

    def __init__(self, folder: Path, account):
        """进度与策略版本必须相容。启动本身不改变账户权限。"""
        self.folder = folder
        self.owner = account.scope.strategy
        state = account.strategy_state(self.owner)
        self.process, self.sock = run_child(folder, "strategy", state=state)
        self.pending = None
        self.ready = False
        self.sent_at = monotonic_ns()

    def close(self, *, discard=False):
        """废弃的实例没有未交接写权限。换版或超时时立即回收，避免等待失联策略。"""
        if discard and self.process.poll() is None:
            self.process.kill()
        close_child(self.process, self.sock)

    def dispatch(self, a, value=None):
        """先交付先前未确认的反馈。过期观察不生成待追信号。"""
        if not self.ready or self.pending or a.paused:
            return False
        flow = a.feedback[self.owner]
        cursor = flow.cursor
        ns = a.ns
        if value is None:
            if cursor == len(flow.items):
                return False
            value = flow.items[cursor]
            boot, received = flow.received[cursor]
            if boot == a.boot and received is not None:
                ns = received
            cursor += 1
        elif cursor != len(flow.items):
            raise RuntimeError("决策前回报尚未消费")
        if isinstance(value, Context) and (self.owner, value.input_version) in a.inputs:
            raise ValueError("策略输入重复")
        kind = type(value).__name__ if value != "poll" else "poll"
        # 记录送入本次决策的那份原始包。策略返回前可能已经更新到下一份报价。
        receipts = (
            {s: a.quote_ns[s] for s in value.quotes if s in a.quote_ns}
            if isinstance(value, Context)
            else {}
        )
        if receipts:
            ns = max(ns, max(receipts.values()))
        self.sent_at = monotonic_ns()
        try:
            send(self.sock, dict(kind=kind, at=a.at, value=value))
        except OSError as error:
            raise StrategyFault("策略接收端失联或输入超过消息容量") from error
        self.pending = (value, cursor, a.epoch, ns, a.at, receipts)
        return True

    def accept(self, a):
        """只在状态和消费进度可共同入账时接受结果；版本变化使旧动作失效。"""
        try:
            msg = receive(self.sock)
        except (EOFError, OSError, ValueError) as error:
            raise StrategyFault("策略退出或回包不完整") from error
        done = monotonic_ns()
        if not isinstance(msg, dict):
            raise StrategyFault("策略回包缺少结构")
        if not self.ready:
            if (
                msg.get("pid") != self.process.pid
                or msg.get("release") != self.folder.name
                or not isinstance(msg.get("initial"), dict)
                or not {"rule", "clock", "coverage"} <= msg.keys()
            ):
                raise StrategyFault("实际加载版本、进程或初始状态与冻结发布不符")
            if msg["coverage"] and "error" in msg["coverage"]:
                raise StrategyFault(msg["coverage"]["error"])
            self.ready = True
            self.sock.setblocking(False)
            a.record(
                "loaded",
                pid=msg["pid"],
                release=msg["release"],
                owner=self.owner,
                rule=msg["rule"],
                clock=msg["clock"],
                coverage=msg["coverage"],
            )
            if a.feedback[self.owner].state is None:
                a.checkpoint(owner=self.owner, cursor=0, state=msg["initial"])
            a.commit()
            return None
        if self.pending is None:
            raise StrategyFault("没有对应投递的回包")
        value, cursor, epoch, ns, delivered_at, receipts = self.pending
        self.pending = None
        if value == "poll":
            try:
                row = msg["sample"]
                if row is not None and epoch == a.epoch and not a.paused:
                    row = MarketInput.model_validate(row)
                    row.check(a.at)
                    if not set(row.quote_symbols) <= set(a.scope.symbols):
                        raise ValueError("报价需求超出本次授权")
                    return row
                return None
            except (KeyError, ValueError) as error:
                raise StrategyFault("策略时钟交付的观察无效") from error
        a.mark(ns)
        market = isinstance(value, Context)
        if not (
            isinstance(msg.get("state"), dict)
            and isinstance(msg.get("actions"), list)
            and type(msg.get("start")) is int
            and type(msg.get("done")) is int
            and self.sent_at <= msg["start"] <= msg["done"] <= done
        ):
            raise StrategyFault("策略未返回可验证的检查点与耗时")
        try:
            actions = [
                (
                    RaiseStop
                    if isinstance(v, dict) and "stop_ref" in v
                    else OrderIntent
                ).model_validate(v)
                for v in msg["actions"]
            ]
        except ValueError as error:
            raise StrategyFault("策略指令格式错误") from error
        refs = {c.client_order_id for c in actions}
        if (
            len(refs) != len(actions)
            or not refs.isdisjoint(a.seen)
            or not refs.isdisjoint(a.command_ids)
        ):
            raise StrategyFault("策略重复使用客户引用")
        a.checkpoint(
            owner=self.owner,
            cursor=cursor,
            state=msg["state"],
            input_id=value.input_version if market else None,
            evidence=dict(
                kind=type(value).__name__,
                payload=value,
                at=delivered_at,
                actions=actions,
                t0=ns,
                quote_ns=receipts,
                dispatched=self.sent_at,
                entered=msg["start"],
                computed=msg["done"],
                received=done,
            ),
        )
        for intent in actions:
            origin = receipts.get(intent.symbol)
            if isinstance(intent, OrderIntent) and intent.condition:
                origin = max(origin or ns, receipts.get(intent.condition.symbol, 0))
            a.propose(
                intent,
                epoch=epoch,
                release=self.folder.name,
                origin_ns=origin,
            )
        a.flush()
        return None
