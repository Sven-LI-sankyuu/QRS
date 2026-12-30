"""在 Windows Python 或 Wine 内以标准库 HTTP 服务封装官方 MetaTrader5。

本文件可独立复制运行，不依赖 QRS 或 Pydantic。串行调用官方 API，只监听回环，
令牌、账户与 magic 在进程启动时绑定；原生错误仅返回类型和错误代码。
"""

import argparse
import hashlib
import hmac
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PROTOCOL_VERSION = "qrs-mt5-2"


def account_identity(server, environment, login):
    """终端账户命名空间不包含部署标识、目录或策略标签。"""
    if not isinstance(server, str) or not server.strip() or server != server.strip():
        raise ValueError("invalid_expected_server")
    return json.dumps(["mt5", server, environment, login], separators=(",", ":"))


def write_digest(path, body):
    """回执同时绑定动作、账户和完整的原请求。"""
    return hashlib.sha256(
        json.dumps([path, body], sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


class ClockGap(ValueError):
    """仅为已通过参数检查的历史请求报告时钟证据范围。"""

    def __init__(self, left, right):
        """保留可信半开区间，不披露终端配置和账号。"""
        self.result = dict(
            error_code="unverified_server_clock_interval",
            valid_from=left.isoformat(),
            valid_until=right.isoformat(),
        )
        super().__init__(self.result["error_code"])


def plain(value):
    """递归转换官方 namedtuple，保持原生字段和数值。"""
    if hasattr(value, "_asdict"):
        return {k: plain(v) for k, v in value._asdict().items()}
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(v) for v in value]
    return value


class BridgeBackend:
    """隔离单账户单 magic 的查询与写入；净额仓位还核对全持仓成交来源。"""

    def __init__(
        self,
        mt5,
        magic,
        login,
        allow_orders=False,
        arm_file=None,
        environment="paper",
        allow_live=False,
        server_clock=None,
        *,
        expected_server,
    ):
        """必须显式绑定账户及正整数魔术号。"""
        if type(magic) is not int or magic <= 0 or type(login) is not int or login <= 0:
            raise ValueError("magic/login 必须为正整数")
        self.mt5, self.magic, self.login = mt5, magic, login
        self.allow_orders, self.arm_file = allow_orders, arm_file
        if (
            type(allow_live) is not bool
            or type(allow_orders) is not bool
            or environment not in {"paper", "live"}
            or (environment == "live" and not allow_live)
        ):
            raise ValueError("invalid_or_unauthorized_environment")
        self.environment = environment
        self.identity = account_identity(expected_server, environment, login)
        self.expected_server = expected_server
        self.called = False
        self.submitted = set()
        self.clock_window = None
        if server_clock is not None:
            if set(server_clock) != {"offset_seconds", "valid_from", "valid_until"}:
                raise ValueError("invalid_server_clock")
            start, end = (
                datetime.fromisoformat(server_clock[k])
                for k in ("valid_from", "valid_until")
            )
            seconds = server_clock["offset_seconds"]
            if (
                start.utcoffset() is None
                or end.utcoffset() is None
                or start >= end
                or type(seconds) is not int
                or abs(seconds) > 50400
            ):
                raise ValueError("invalid_server_clock")
            self.clock_window = (start, end, timedelta(seconds=seconds))

    def clock_offset(self, at):
        """只在发布核验的 UTC 区间内使用服务器钟面偏移。"""
        if self.clock_window is None:
            return timedelta(0)
        start, end, offset = self.clock_window
        if not start <= at < end:
            raise ValueError("unverified_server_clock_interval")
        return offset

    def utc_record(self, row):
        """保留协议原始时间戳，统一按 UTC 返回有值的毫秒字段。"""
        if self.clock_window is None:
            return row
        row = row.copy()
        for field in ("time_msc", "time_setup_msc", "time_done_msc"):
            if not row.get(field):
                continue
            raw = row[field]
            utc = datetime.fromtimestamp(raw / 1000, UTC) - self.clock_window[2]
            offset = self.clock_offset(utc)
            row["server_" + field] = raw
            row[field] = raw - int(offset.total_seconds()) * 1000
            seconds = field.removesuffix("_msc")
            if seconds in row:
                row[seconds] = row[field] // 1000
        return row

    def call(self, name, *args, **kwargs):
        """官方 None 表示错误，空元组表示已核验的空结果。"""
        result = getattr(self.mt5, name)(*args, **kwargs)
        if result is None:
            raise RuntimeError(f"mt5_{name}_failed")
        return plain(result)

    def account(self):
        """每次请求核对账户，防止终端被人工切换。"""
        row = self.call("account_info")
        if row["login"] != self.login or row.get("server") != self.expected_server:
            raise PermissionError("account_identity_mismatch")
        if row["trade_mode"] not in ({0, 1} if self.environment == "paper" else {2}):
            raise PermissionError("account_environment_mismatch")
        return row

    def owned_positions(self, symbol=None, *, rows=None):
        """净额仓位的全部开仓历史须归属当前 magic，对冲仓位保留独立票号。"""
        account = self.account()
        if rows is None:
            rows = self.call("positions_get", **({"symbol": symbol} if symbol else {}))
        if account["margin_mode"] != 2:
            for row in rows:
                if row["magic"] != self.magic:
                    if symbol:
                        raise PermissionError("netting_symbol_owned_by_other_magic")
                    continue
                history = self.call("history_deals_get", position=row["identifier"])
                trades = [r for r in history if r["type"] in {0, 1}]
                if not trades or any(
                    r["magic"] != self.magic
                    or r["symbol"] != row["symbol"]
                    or r["position_id"] != row["identifier"]
                    for r in trades
                ):
                    raise PermissionError("netting_position_mixed_magic")
                net = sum(
                    Decimal(str(r["volume"])) * (1 if r["type"] == 0 else -1)
                    for r in trades
                )
                if len({r["ticket"] for r in trades}) != len(trades) or net != Decimal(
                    str(row["volume"])
                ) * (1 if row["type"] == 0 else -1):
                    raise PermissionError("netting_position_history_mismatch")
        return [r for r in rows if r["magic"] == self.magic]

    def dispatch(self, path, args, *, contract=None):
        """限定端点及参数集合，所有读写首先校验账户。"""
        account = self.account()
        if (
            path
            in {
                "/health",
                "/account",
                "/terminal_info",
                "/positions",
                "/orders",
            }
            and args
        ):
            raise ValueError("unexpected_query_parameters")
        if path == "/health":
            terminal = self.call("terminal_info")
            if not terminal["connected"]:
                raise RuntimeError("terminal_disconnected")
            return {"healthy": True, "login": account["login"]}
        if path == "/account":
            return account
        if path == "/terminal_info":
            return self.call("terminal_info")
        if path in {"/symbol_info", "/tick"}:
            if set(args) != {"symbol"} or not isinstance(args["symbol"], str):
                raise ValueError("symbol_required")
            if not self.mt5.symbol_select(args["symbol"], True):
                raise ValueError("symbol_unavailable")
            if path == "/symbol_info":
                return self.call("symbol_info", args["symbol"])
            return self.utc_record(self.call("symbol_info_tick", args["symbol"]))
        if path == "/margin":
            if set(args) != {"symbol", "side", "quantity", "price"} or args[
                "side"
            ] not in {"buy", "sell"}:
                raise ValueError("invalid_margin_request")
            volume, price = (Decimal(str(args[k])) for k in ("quantity", "price"))
            if any(not v.is_finite() or v <= 0 for v in (volume, price)):
                raise ValueError("invalid_margin_request")
            amount = self.call(
                "order_calc_margin",
                0 if args["side"] == "buy" else 1,
                args["symbol"],
                float(volume),
                float(price),
            )
            if not Decimal(str(amount)).is_finite() or amount <= 0:
                raise ValueError("unverified_margin_requirement")
            return {"amount": str(amount), "currency": account["currency"]}
        if path == "/risk/inventory":
            if args and args != {"verify": "ownership"}:
                raise ValueError("unexpected_query_parameters")
            positions = self.call("positions_get")
            orders = self.call("orders_get")
            result = {"positions": positions, "orders": orders}
            if args:
                result["owned"] = len(self.owned_positions(rows=positions)) == len(
                    positions
                )
            self.account()
            return result
        if path == "/positions":
            return self.owned_positions()
        if path == "/orders":
            return [r for r in self.call("orders_get") if r["magic"] == self.magic]
        if path in {"/history/deals", "/history/orders"}:
            if set(args) != {"start", "end_exclusive"}:
                raise ValueError("history_interval_required")
            start, end = map(
                datetime.fromisoformat, (args["start"], args["end_exclusive"])
            )
            if start.utcoffset() is None or end.utcoffset() is None or start >= end:
                raise ValueError("invalid_history_interval")
            if self.clock_window:
                left, right, _ = self.clock_window
                if start < left or end > right:
                    raise ClockGap(left, right)
            rows = self.call(
                "history_deals_get" if path.endswith("deals") else "history_orders_get",
                start + self.clock_offset(start),
                end + self.clock_offset(end - timedelta(microseconds=1)),
            )
            return [
                r
                for r in map(self.utc_record, rows)
                if start.timestamp()
                <= r.get("time_msc", r.get("time_setup_msc", 0)) / 1000
                < end.timestamp()
                and (
                    r["magic"] == self.magic
                    or (
                        path.endswith("deals")
                        and r["magic"] == 0
                        and r["type"] not in {0, 1}
                    )
                )
            ]
        if path == "/order/cancel":
            if set(args) != {"order_id"} or type(args["order_id"]) is not int:
                raise ValueError("invalid_cancel_request")
            self.authorize_write()
            rows = self.call("orders_get", ticket=args["order_id"])
            if len(rows) != 1 or rows[0]["magic"] != self.magic:
                raise PermissionError("order_not_owned")
            return self.native_write(
                {"action": 8, "order": args["order_id"], "magic": self.magic},
            )
        if path == "/order/send":
            return self.send(args, contract=contract)
        raise KeyError("unknown_endpoint")

    def authorize_write(self):
        """只读桥接拒绝全部写入，交易桥接重验当前账户和终端人工开关。"""
        if not self.allow_orders:
            raise PermissionError("observation_only")
        if self.arm_file:
            if not Path(self.arm_file).is_file():
                raise PermissionError("human_arm_required")
            arm = json.loads(Path(self.arm_file).read_text())
            if arm != {
                "login": self.login,
                "server": self.expected_server,
                "environment": self.environment,
                "magic": self.magic,
                "allow_order_submission": True,
            }:
                raise PermissionError("human_arm_required")
        terminal = self.call("terminal_info")
        account = self.account()
        if (
            not terminal["trade_allowed"]
            or terminal["tradeapi_disabled"]
            or not account["trade_allowed"]
            or not account["trade_expert"]
        ):
            raise PermissionError("terminal_trading_disabled")

    def native_write(self, request, deadline=None):
        """同步记录调用边界及官方回执，从专属桥接日志核对未知提交。"""
        identity = str(request.get("comment") or request["order"])
        digest = hashlib.sha256(identity.encode()).hexdigest()
        logger = logging.getLogger("qrs.mt5")
        logger.warning(
            "order_send preflight id_sha256=%s action=%s", digest, request["action"]
        )
        self.authorize_write()
        if deadline is not None and datetime.now(UTC) >= deadline:
            raise PermissionError("order_expired_at_boundary")
        if request["action"] != 8:
            if identity in self.submitted:
                raise PermissionError("client_order_identity_conflict")
            self.submitted.add(identity)
        self.called = True
        result = self.mt5.order_send(request)
        self.account()
        if result is None:
            logger.error(
                "order_send unknown id_sha256=%s sdk_code=%s",
                digest,
                self.mt5.last_error()[0],
            )
            raise RuntimeError("mt5_order_send_failed")
        row = plain(result)
        logger.warning(
            "order_send result id_sha256=%s retcode=%s order=%s deal=%s",
            digest,
            row["retcode"],
            row.get("order"),
            row.get("deal"),
        )
        return row

    def send(self, request, *, contract=None):
        """重查实时交易规格与归属，禁止透传原生 magic 或 position 字段。"""
        fields = {
            "client_order_id",
            "symbol",
            "side",
            "quantity",
            "order_type",
            "limit_price",
            "time_in_force",
            "reduce_only",
            "position_id",
        }
        if (
            set(request) != fields | {"submit_before"}
            or request["side"] not in {"buy", "sell"}
            or request["order_type"] not in {"market", "limit"}
            or request["time_in_force"] not in {"day", "gtc"}
            or type(request["reduce_only"]) is not bool
            or not isinstance(request["client_order_id"], str)
            or not request["client_order_id"].isascii()
            or not request["client_order_id"].isprintable()
            or not 1 <= len(request["client_order_id"]) <= 31
            or not isinstance(request["symbol"], str)
            or not request["symbol"]
            or (
                request["position_id"] is not None
                and not isinstance(request["position_id"], str)
            )
        ):
            raise ValueError("invalid_order_request")
        self.authorize_write()
        account = self.account()
        deadline = request["submit_before"]
        if deadline is not None:
            deadline = datetime.fromisoformat(deadline)
            if deadline.utcoffset() is None:
                raise ValueError("invalid_deadline")
        symbol = request["symbol"]
        spec = self.dispatch("/symbol_info", {"symbol": symbol})
        quantity = Decimal(str(request["quantity"]))
        if (
            not quantity.is_finite()
            or not Decimal(str(spec["volume_min"]))
            <= quantity
            <= Decimal(str(spec["volume_max"]))
            or quantity % Decimal(str(spec["volume_step"]))
        ):
            raise ValueError("invalid_volume_step")
        if Decimal(str(spec["trade_contract_size"])) <= 0:
            raise ValueError("invalid_contract_size")
        buy = request["side"] == "buy"
        positions = self.owned_positions(symbol)
        active = self.call("orders_get")
        if any(
            r["magic"] == self.magic and r.get("comment") == request["client_order_id"]
            for r in active
        ):
            raise PermissionError("client_order_identity_conflict")
        if account["margin_mode"] != 2 and any(
            row["magic"] != self.magic and row["symbol"] == symbol for row in active
        ):
            raise PermissionError("netting_symbol_has_foreign_order")
        native = {
            "action": 1 if request["order_type"] == "market" else 5,
            "symbol": symbol,
            "volume": float(quantity),
            "magic": self.magic,
            "comment": request["client_order_id"],
            "type": (0 if buy else 1)
            if request["order_type"] == "market"
            else (2 if buy else 3),
            "type_time": 0 if request["time_in_force"] == "gtc" else 1,
        }
        if request["position_id"] is not None or request["reduce_only"]:
            matches = (
                [r for r in positions if str(r["ticket"]) == request["position_id"]]
                if request["position_id"] is not None
                else positions
            )
            if (
                len(matches) != 1
                or matches[0]["type"] == (0 if buy else 1)
                or quantity > Decimal(str(matches[0]["volume"]))
            ):
                raise ValueError("invalid_reduce_only_position")
            if request["order_type"] != "market":
                raise ValueError("reduce_only_requires_market_order")
            native["position"] = matches[0]["ticket"]
        elif account["margin_mode"] == 2 and request["position_id"] is not None:
            raise ValueError("hedging_position_required")
        tick = self.dispatch("/tick", {"symbol": symbol})
        age = datetime.now(UTC).timestamp() - tick["time_msc"] / 1000
        if not 0 <= age <= 30:
            raise ValueError("stale_quote")
        if request["order_type"] == "limit":
            price = Decimal(str(request["limit_price"]))
            if (
                not price.is_finite()
                or price <= 0
                or price % Decimal(str(spec["trade_tick_size"]))
            ):
                raise ValueError("invalid_price_tick")
            native["price"], native["type_filling"] = float(price), 2
        else:
            if request["limit_price"] is not None:
                raise ValueError("market_limit_price_forbidden")
            native["price"] = tick["ask"] if buy else tick["bid"]
            if spec["filling_mode"] & 1:
                native["type_filling"] = 0
            elif spec["filling_mode"] & 2:
                native["type_filling"] = 1
            elif spec["trade_exemode"] != 2:
                native["type_filling"] = 2
            else:
                raise ValueError("unsupported_filling_mode")
        if contract is not None:
            self.check_managed(contract, native, deadline)
        return self.native_write(native, deadline)

    def check_managed(self, contract, native, deadline):
        """终端写入前重读整户与品种。受管模拟仅允许从空仓开多或按唯一原票减仓。"""
        symbol = native["symbol"]
        row = self.dispatch("/symbol_info", {"symbol": symbol})
        account = self.account()
        modes = [
            value for flag, value in ((1, 0), (2, 1)) if row["filling_mode"] & flag
        ]
        if row["trade_exemode"] != 2:
            modes.append(2)
        fields = {
            "contract_size": "trade_contract_size",
            "volume_min": "volume_min",
            "volume_step": "volume_step",
            "price_tick": "trade_tick_size",
        }
        if (
            self.environment != "paper"
            or not deadline
            or native["action"] != 1
            or account["margin_mode"] not in (0, 1, 2)
            or contract["account_mode"]
            != ("hedging" if account["margin_mode"] == 2 else "netting")
            or contract["symbol"] != symbol
            or contract["volume_unit"] != "lot"
            or not contract["currency"]
            == account["currency"]
            == row["currency_profit"]
            == "USD"
            or contract["filling_modes"] != modes
            or native["type_filling"] not in modes
            or row.get("trade_mode") != 4
            or not row.get("order_mode", 0) & 1
            or any(
                Decimal(contract[k]) != Decimal(str(row[v])) for k, v in fields.items()
            )
            or Decimal(str(native["volume"])) > Decimal(str(row["volume_max"]))
        ):
            raise PermissionError("managed_contract_changed")
        positions = self.call("positions_get")
        if (
            self.call("orders_get")
            or len(positions) != len(self.owned_positions(rows=positions))
            or (native["type"] == 0 and (positions or "position" in native))
            or (
                native["type"] == 1
                and (
                    len(positions) != 1
                    or positions[0]["symbol"] != symbol
                    or positions[0]["type"] != 0
                    or native.get("position") != positions[0]["ticket"]
                    or native["volume"] > positions[0]["volume"]
                )
            )
        ):
            raise PermissionError("managed_inventory_changed")


def valid_token(token):
    """桥接服务与离线配置检查共用令牌长度约束。"""
    return isinstance(token, str) and len(token) >= 24


def create_server(backend, token, port=0, host="127.0.0.1"):
    """构造只监听回环的真实 HTTP 服务，测试可注入假官方后端。"""
    if host != "127.0.0.1" or not valid_token(token):
        raise ValueError("桥接必须绑定回环及至少 24 字符令牌")

    class Handler(BaseHTTPRequestHandler):
        """阻止日志携带令牌和查询，统一响应绑定 magic。"""

        def setup(self):
            """对本地慢客户端施加有界读取超时。"""
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *args):
            """不输出含账户或令牌的访问内容。"""

        def handle_request(self):
            """先鉴权再解析请求，查询和写入路径分别限制 HTTP 方法。"""
            status, result = 200, None
            digest = None
            backend.called = False
            try:
                if not hmac.compare_digest(
                    self.headers.get("X-QRS-Bridge-Token", ""), token
                ):
                    raise PermissionError("bridge_unauthorized")
                parts = urlsplit(self.path)
                if self.command == "POST":
                    if (
                        parts.path not in {"/order/send", "/order/cancel"}
                        or parts.query
                    ):
                        raise ValueError("invalid_post_endpoint")
                    length = int(self.headers.get("Content-Length", 0))
                    if not 0 < length <= 65536:
                        raise ValueError("invalid_body_size")
                    body = json.loads(self.rfile.read(length))
                    digest = write_digest(parts.path, body)
                    if (
                        not isinstance(body, dict)
                        or set(body)
                        != {"version", "account", "magic", "request", "contract"}
                        or body["version"] != PROTOCOL_VERSION
                        or body["account"] != backend.identity
                        or body["magic"] != backend.magic
                    ):
                        raise ValueError("invalid_write_binding")
                    args = body["request"]
                else:
                    if parts.path.startswith("/order/"):
                        raise ValueError("write_requires_post")
                    raw = parse_qs(parts.query, strict_parsing=True)
                    if any(len(v) != 1 for v in raw.values()):
                        raise ValueError("duplicate_query")
                    args = {k: v[0] for k, v in raw.items()}
                if not isinstance(args, dict):
                    raise ValueError("object_required")
                result = backend.dispatch(
                    parts.path,
                    args,
                    contract=body["contract"] if self.command == "POST" else None,
                )
            except PermissionError as error:
                status, result = 403, {"error_code": str(error)}
            except ClockGap as gap:
                status, result = 400, gap.result
            except (KeyError, ValueError, TypeError):
                status, result = 400, {"error_code": "invalid_request"}
            except (RuntimeError, OSError):
                status, result = 503, {"error_code": "mt5_unavailable"}
            envelope = {
                "version": PROTOCOL_VERSION,
                "magic": backend.magic,
                "result": result,
                "account_sha256": hashlib.sha256(backend.identity.encode()).hexdigest(),
            }
            if digest:
                envelope["request_sha256"] = digest
                envelope["phase"] = (
                    ("returned" if status == 200 else "unknown")
                    if backend.called
                    else "not_submitted"
                )
            body = json.dumps(
                envelope,
                allow_nan=False,
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            """处理只读端点。"""
            self.handle_request()

        def do_POST(self):
            """处理单次写入端点。"""
            self.handle_request()

    return HTTPServer((host, port), Handler)


def main():
    """独立 Windows Python 入口；令牌从环境读取，禁止放命令行。"""
    import MetaTrader5 as mt5

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--magic", type=int, required=True)
    parser.add_argument("--login", type=int, required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--terminal", required=True)
    parser.add_argument("--server-clock", type=json.loads)
    parser.add_argument("--allow-orders", action="store_true")
    parser.add_argument("--arm-file")
    parser.add_argument("--environment", choices=["paper", "live"], default="paper")
    parser.add_argument("--allow-live", action="store_true")
    args = parser.parse_args()
    if not mt5.initialize(path=args.terminal, portable=True):
        raise RuntimeError("MT5 initialize failed")
    try:
        backend = BridgeBackend(
            mt5,
            args.magic,
            args.login,
            args.allow_orders,
            args.arm_file,
            args.environment,
            args.allow_live,
            args.server_clock,
            expected_server=args.server,
        )
        backend.account()
        create_server(
            backend, os.environ["QRS_MT5_BRIDGE_TOKEN"], args.port
        ).serve_forever()
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()
