"""将原生委托交给已取得发送权的账户会话，并把真实回报送入 VN.py 订单管理引擎。"""

import time
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

from vnpy.trader.constant import Direction, Exchange, Offset, OrderType, Product, Status
from vnpy.trader.gateway import BaseGateway
from vnpy.trader.object import (
    AccountData,
    ContractData,
    OrderData,
    PositionData,
    TradeData,
)

from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus


class AccountGateway(BaseGateway):
    """美股组合代表使用 SMART 路由，所有价格、数量和回报来自所选券商。"""

    default_name = "QRS"
    exchanges = [Exchange.SMART, Exchange.LOCAL]

    def connect(self, setting):
        """绑定已验证会话，向原生引擎报告每个已选合约。"""
        self.session = setting["session"]
        self.store = setting["store"]
        self.tickets = {}
        self.filled = defaultdict(Decimal)
        self.progress = {}
        self.reported = {}
        self.position_symbols = set()
        self.event_id = None
        self.sequence = 0
        self.decision_id = None
        self.target_timing = None
        self.action_decisions = {
            e.payload["client_id"]: e.payload.get("decision_id")
            for e in self.store.iter_kind_events({"vnpy_action"})
        }
        self.symbols = set(
            getattr(self.session, "contract_symbols", self.session.manifest.symbols)
        )
        if not self.symbols or not self.symbols <= set(self.session.manifest.symbols):
            raise ValueError("会话合约为空或超出发布范围")
        self.specs = {s: self.session.broker.symbol_spec(s) for s in self.symbols}
        spot = self.spot = any(s.binance for s in self.specs.values())
        lots = any(s.volume_unit == "lot" for s in self.specs.values())
        self.exchange = Exchange.LOCAL if spot or lots else Exchange.SMART
        rules = {}
        if spot:
            from qrs.strategy.implementations.multi_factor_rank import (
                SpotRankParameters,
            )

            p = SpotRankParameters.model_validate(
                self.session.manifest.strategy_parameters
            )
            rules = {rule.identity: rule for rule in p.instruments}
            if set(rules) != self.symbols:
                raise ValueError("现货部署标的与冻结规格不符")
        for symbol in self.symbols:
            spec = self.specs[symbol]
            if spot:
                if (
                    spec.binance != rules[symbol]
                    or not self.session.broker.capabilities().fractional
                ):
                    raise ValueError("现货券商步长或规格与冻结版本不符")
            elif lots:
                if (
                    not self.session.broker.capabilities().fractional
                    or spec.volume_unit != "lot"
                    or spec.currency != "USD"
                    or len(self.specs) != 1
                ):
                    raise ValueError("缺少已冻结单品种手数合同")
            elif (
                spec.currency != "USD"
                or spec.contract_size != 1
                or spec.volume_step != 1
            ):
                raise ValueError("当前原生组合部署要求美元计价的整股合约")
            self.on_contract(
                ContractData(
                    symbol=symbol,
                    exchange=self.exchange,
                    name=symbol,
                    product=Product.SPOT
                    if spot
                    else Product.CFD
                    if lots
                    else Product.EQUITY,
                    size=float(spec.contract_size),
                    pricetick=float(spec.price_tick),
                    min_volume=float(spec.volume_step),
                    gateway_name=self.gateway_name,
                )
            )

    def subscribe(self, req):
        """订阅由发布选定的输入源供给，拒绝扩大标的范围。"""
        if req.symbol not in self.symbols or req.exchange != self.exchange:
            raise ValueError("原生行情订阅越出冻结范围")

    def send_order(self, req):
        """按发布、输入和序号固定客户身份，只允许经账户风控发送。"""
        if (
            not self.event_id
            or req.exchange != self.exchange
            or req.type != OrderType.LIMIT
            or req.symbol not in self.symbols
        ):
            raise ValueError("原生委托缺少有效输入或超出能力范围")
        self.sequence += 1
        identity = [self.session.manifest.release_id, self.event_id, str(self.sequence)]
        key = sha256("\0".join(identity).encode()).hexdigest()[:40]
        if self.exchange == Exchange.LOCAL:
            key = key[:36]
        request = BrokerOrderRequest(
            client_order_id=key,
            symbol=req.symbol,
            quantity=Decimal(str(req.volume)),
            side="buy" if req.direction == Direction.LONG else "sell",
            order_type="limit",
            limit_price=Decimal(str(req.price)),
            reduce_only=req.offset == Offset.CLOSE,
            time_in_force="gtc" if self.exchange == Exchange.LOCAL else "day",
        )
        timing = self.target_timing
        if timing is not None and not (
            timing.effective_at <= self.session.clock.now() < timing.expires_at
        ):
            raise ValueError("目标不在有效期内，禁止提交券商委托")
        if timing is not None and getattr(self.session, "uses_account_service", False):
            request = request.model_copy(update={"submit_before": timing.expires_at})
        self.record_submission(request)
        try:
            if timing is not None and not (
                timing.effective_at <= self.session.clock.now() < timing.expires_at
            ):
                raise ValueError("目标不在有效期内，禁止提交券商委托")
            result = self.session.submit_order(request)
        except Exception as error:
            self.record_failure(request, error)
            raise
        self.tickets[result.order_id] = result
        self.record_order_result(result)

        return f"{self.gateway_name}.{result.order_id}"

    def record_submission(self, request):
        """发送前记下本策略的稳定客户号，使崩溃后的回执仍可认领。"""
        prior = self.store.event("vnpy-send:" + request.client_order_id)
        if prior:
            if (
                prior.kind != "vnpy_submission"
                or prior.payload["request"] != request.model_dump(mode="json")
                or prior.payload["client_id"] != request.client_order_id
                or prior.payload["release_id"] != self.session.manifest.release_id
                or (
                    self.decision_id
                    and prior.payload["decision_id"] != self.decision_id
                )
            ):
                raise ValueError("原发送标识与持久意图不符")
            return prior
        return self.store.append(
            "vnpy_submission",
            {
                "client_id": request.client_order_id,
                "decision_id": self.decision_id
                or self.action_decisions.get(request.client_order_id),
                "request": request.model_dump(mode="json"),
                "at": self.session.clock.now().isoformat(),
                "release_id": self.session.manifest.release_id,
            },
            "vnpy-send:" + request.client_order_id,
        )

    def cancel_order(self, req):
        """撤单只接受本策略已知票号，并保留未知撤单的账户锁。"""
        if req.orderid not in self.tickets:
            raise ValueError("撤单票号不属于本策略")
        self.session.cancel_order(req.orderid)

    def record_order_result(self, receipt, *, client_id=None):
        """保留每次已知条款与状态，历史查询不读取未来的最终状态。"""
        reader = getattr(type(self.session.broker), "order_times", None)
        timing = reader(self.session.broker, receipt) if callable(reader) else {}
        self.store.append(
            "order_processing_result",
            dict(
                **({"order_timing": timing} if timing else {}),
                client_id=client_id or receipt.request.client_order_id,
                at=self.session.clock.now().isoformat(),
                status=receipt.state,
                order_id=receipt.order_id,
                receipt=receipt.model_dump(mode="json"),
            ),
        )

    def record_failure(self, request, error):
        """账户日志证明停在发送前时报告拦截，其余异常保持结果未确认。"""
        phase = self.session.submission_phase(request.client_order_id)
        self.store.append(
            "order_processing_result",
            dict(
                client_id=request.client_order_id,
                at=self.session.clock.now().isoformat(),
                status="blocked"
                if phase in {"not_submitted", "retired_before_send"}
                else "unconfirmed",
                processing_reason=str(error),
                phase=phase,
            ),
        )

    def order_data(self, receipt):
        """原生缓存保留实际累计成交数量。"""
        request = receipt.request
        order = OrderData(
            symbol=request.symbol,
            exchange=self.exchange,
            orderid=receipt.order_id,
            type={
                "limit": OrderType.LIMIT,
                "stop": OrderType.STOP,
                "market": OrderType.MARKET,
            }[request.order_type],
            direction=Direction.LONG if request.side == "buy" else Direction.SHORT,
            offset=Offset.CLOSE if request.reduce_only else Offset.OPEN,
            price=float(request.limit_price or request.stop_price or 0),
            volume=float(request.quantity),
            traded=float(receipt.filled_quantity),
            status={
                "open": Status.NOTTRADED,
                "partially_filled": Status.PARTTRADED,
                "filled": Status.ALLTRADED,
                "canceled": Status.CANCELLED,
                "rejected": Status.REJECTED,
            }[receipt.state],
            datetime=receipt.submitted_at,
            gateway_name=self.gateway_name,
        )
        order.extra = {"fact": receipt, "at": self.session.clock.now()}
        return order

    def refresh(self, since, seen, *, decision_batch=None, on_fills=None):
        """以持久票号和逐笔成交核对策略归属，重复回执不会重复更新仓位。"""
        started = time.monotonic_ns()
        if decision_batch is not None:
            _, until, entries = decision_batch
        else:
            until = self.session.clock.now()
            # 券商读取半开区间；Python 时间的下一微秒使已发生在当前时刻的成交可见。
            entries = (
                self.session.broker.fetch_statement_entries(
                    since, until + timedelta(microseconds=1)
                )
                if since <= until
                else ()
            )
        self.session.record_statements(entries)
        persisted = time.monotonic_ns()
        for ticket, prior in self.tickets.items():
            if prior.state in {"open", "partially_filled"}:
                from qrs.brokers.accounts.read_timing import measure_read

                with measure_read("order_status"):
                    reader = getattr(self.session.broker, "confirmed_order_batch", None)
                    result = (
                        reader(decision_batch[0], ticket, prior.request)
                        if decision_batch and callable(reader)
                        else None
                    )
                    self.tickets[ticket] = result or self.session.order_status(
                        ticket, prior.request
                    )

        delivered = self.deliver(entries, seen, until, complete=True)
        if delivered and on_fills:
            on_fills(
                delivered, started, persisted, time.monotonic_ns(), source="refresh"
            )
        changes = {}
        for ticket, receipt in self.tickets.items():
            if self.reported.get(ticket) != receipt:
                self.record_order_result(receipt)
                order = self.order_data(receipt)
                self.on_order(order)
                changes[ticket] = order
        self._require_consumed(changes.values())
        for ticket in changes:
            self.reported[ticket] = self.tickets[ticket]
        return [
            row for row in entries if row.kind == "fee" and row.linked_entry_id in seen
        ]

    def _require_consumed(self, events):
        """原生引擎会忽略缺少策略路由的消息，队列清空后仍须核对回调是否成功。"""
        if any(not item.extra.get("consumed") for item in events):
            self.event_engine.call(lambda: None)
            if any(not item.extra.get("consumed") for item in events):
                raise ValueError("原生订单或成交尚未被所属策略消费")

    def deliver(self, entries, seen, until, *, complete):
        """逐笔只在策略回调成功后计入累计。晚到的整户回读不能抹掉已交付的增量。"""
        batch = {}
        pending = {}
        trades = []
        amounts = defaultdict(Decimal)
        for entry in entries:
            if entry.kind != "fill" or entry.order_id not in self.tickets:
                continue
            if entry.entry_id in batch:
                if entry != batch[entry.entry_id]:
                    raise ValueError("同批成交身份冲突")
                continue
            batch[entry.entry_id] = entry
            status = self.tickets[entry.order_id]
            request = status.request
            if entry.client_order_id and entry.client_order_id not in {
                request.client_order_id,
                request.original_client_id,
            }:
                continue
            if (
                not entry.client_order_id
                and self.session.manifest.broker.kind == "ibkr"
            ):
                raise ValueError("逐笔缺少原单引用，禁止按短票回调策略")
            order = self.order_data(status)
            if (
                entry.symbol != order.symbol
                or entry.quantity is None
                or not entry.quantity
                or not entry.price
                or (entry.quantity > 0) != (order.direction == Direction.LONG)
            ):
                raise ValueError("成交回报缺少核验所需的标的、数量或价格")
            identity = request.original_client_id or request.client_order_id
            record = [entry.order_id, identity, str(entry.quantity), str(entry.price)]
            if entry.entry_id in self.progress:
                prior = self.progress[entry.entry_id]
                if (
                    prior[:2] != record[:2]
                    or Decimal(prior[2]) != entry.quantity
                    or Decimal(prior[3]) != entry.price
                    or entry.entry_id not in seen
                ):
                    raise ValueError("成交执行编号与已消费原件冲突")
                continue
            amounts[entry.order_id] += abs(entry.quantity)
            total = self.filled.get(entry.order_id, 0) + amounts[entry.order_id]
            if total > request.quantity:
                raise ValueError("累计成交超过原票数量")
            if (
                status.state in {"canceled", "rejected", "filled"}
                and total > status.filled_quantity
            ):
                raise ValueError("逐笔数量与原票终态冲突")
            pending[entry.entry_id] = record
            if entry.entry_id in seen:
                continue
            if entry.source == "ibkr_flex_execution":
                raise ValueError("历史报表不得触发未见的策略成交回调")
            trade = TradeData(
                symbol=entry.symbol,
                exchange=order.exchange,
                orderid=entry.order_id,
                tradeid=entry.entry_id,
                direction=order.direction,
                offset=order.offset,
                price=float(entry.price),
                volume=float(abs(entry.quantity)),
                datetime=entry.occurred_at,
                gateway_name=self.gateway_name,
            )
            # 保留原始流水，策略只消费该票首次提交的稳定身份。
            fact = entry.model_copy(update={"client_order_id": identity})
            trade.extra = {"fact": fact, "source_fact": entry, "at": until}
            trades.append(trade)
        if complete and seen - self.progress.keys() - pending.keys():
            raise ValueError("无法从整户原件重建已消费逐笔归属")
        for trade in trades:
            self.on_trade(trade)
        self._require_consumed(trades)
        self.progress.update(pending)
        for ticket, amount in amounts.items():
            self.filled[ticket] += amount
        seen.update(pending)
        return [trade.extra["source_fact"] for trade in trades]

    def restore(self, receipts, *, progress=None, seen=(), unreported=()):
        """还原已消费逐笔。上一版检查点须在首次完整读取时核清原始流水。"""
        self.tickets = {
            k: BrokerOrderStatus.model_validate(v) for k, v in receipts.items()
        }
        self.progress = dict(progress or {})
        self.filled = defaultdict(Decimal)
        if progress is not None and self.progress.keys() != set(seen):
            raise ValueError("逐笔消费进度与检查点编号不符")
        for ticket, root, quantity, price in self.progress.values():
            receipt = self.tickets[ticket]
            request = receipt.request
            amount = Decimal(quantity)
            self.filled[ticket] += abs(amount)
            if (
                receipt.order_id != ticket
                or (request.original_client_id or request.client_order_id) != root
                or not amount
                or (amount > 0) != (request.side == "buy")
                or Decimal(price) <= 0
                or self.filled[ticket] > request.quantity
                or receipt.state in {"canceled", "rejected", "filled"}
                and self.filled[ticket] > receipt.filled_quantity
            ):
                raise ValueError("逐笔消费进度与原票冲突")
        if (
            len(set(unreported)) != len(unreported)
            or set(unreported) - self.tickets.keys()
        ):
            raise ValueError("未投递订单缺少唯一原票")
        self.reported = {k: v for k, v in self.tickets.items() if k not in unreported}

    def unreported(self):
        """原票状态可能先于回调消费进入检查点，重启时只补尚未投递的状态。"""
        return sorted(k for k, v in self.tickets.items() if self.reported.get(k) != v)

    def reconcile_unreported_cancel(self, checkpoint):
        """旧检查点停机修复。只补有未结回报和原账撤单终态双重证据的普通单。"""
        if not self.session.shutdown_only or self.session.armed:
            raise PermissionError("撤单回报核对要求原发布停机")
        terminal = {
            k: v
            for k, v in self.tickets.items()
            if v.state == "canceled"
            and v.broker_status in {"Cancelled", "ApiCancelled"}
            and not v.request.persistent_protection
        }
        if not terminal:
            return
        last = {}
        for event in self.store.iter_kind_events(
            {"order_processing_result"}, through_sequence=checkpoint.sequence
        ):
            row = event.payload
            key = row.get("order_id")
            if key in terminal and row.get("receipt"):
                last[key] = BrokerOrderStatus.model_validate(row["receipt"])
        for key, prior in last.items():
            if prior.state not in {"open", "partially_filled"}:
                continue
            saved = terminal[key]
            if (
                prior.request != saved.request
                or prior.order_id != key
                or saved.filled_quantity != prior.filled_quantity
                or self.filled[key] != saved.filled_quantity
            ):
                raise ValueError("已撤普通单和原回报或已消费逐笔不符")
            actual = self.session.reconcile_cancellation(
                key, client_id=saved.request.client_order_id
            )
            if (
                actual.state != saved.state
                or actual.request != saved.request
                or actual.order_id != key
                or actual.filled_quantity != saved.filled_quantity
            ):
                raise ValueError("原账未确认普通单已撤")
            del self.reported[key]

    def refresh_portfolio(self, *, decision_batch=None):
        """支持整户核验的券商用同一次请求更新资金和持仓。"""
        batch = getattr(self.session.broker, "portfolio_snapshot", None)
        if decision_batch is not None or callable(batch):
            snapshot, positions, _ = (
                decision_batch[0] if decision_batch is not None else batch()
            )
            self.query_account(snapshot)
            self.query_position(positions)
        else:
            self.query_account()
            self.query_position()

    def query_account(self, snapshot=None):
        """把整账户净值送入订单管理引擎。"""
        snapshot = snapshot or self.session.broker.account_snapshot()
        self.on_account(
            AccountData(
                accountid=snapshot.account_id,
                balance=float(snapshot.equity),
                frozen=float(snapshot.equity - snapshot.available_funds),
                gateway_name=self.gateway_name,
            )
        )

    def query_position(self, rows=None):
        """推送券商实际持仓，策略自己的仓位只由所属成交更新。"""
        positions = defaultdict(Decimal)
        tickets = defaultdict(list)
        for p in self.session.broker.positions() if rows is None else rows:
            if p.symbol in self.symbols:
                positions[p.symbol] += p.quantity
                tickets[p.symbol].append(p)
        for symbol in self.position_symbols | positions.keys():
            row = PositionData(
                symbol=symbol,
                exchange=self.exchange,
                direction=Direction.NET,
                volume=float(positions.get(symbol, 0)),
                gateway_name=self.gateway_name,
            )
            row.extra = dict(
                tickets=tuple(tickets[symbol]),
                gross=sum((abs(p.quantity) for p in tickets[symbol]), Decimal(0)),
            )
            self.on_position(row)
        self.position_symbols = set(positions)

    def close(self):
        """外层账户会话在释放发送锁时关闭连接。"""
