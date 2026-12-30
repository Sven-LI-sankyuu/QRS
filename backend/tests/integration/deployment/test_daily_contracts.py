"""全天排名作为原始输入保留，只将每日声明的合约和已核责任交给原生引擎。"""

import hashlib
import json
from types import SimpleNamespace

import pytest

from qrs.deployment.controls.session_inputs import session_contracts


class Daily:
    """声明简化的日包筛选，不接触账户或行情。"""

    def load_state(self, state):
        """从原组合恢复持仓。"""
        self.carried = state["carried"]

    def preflight(self, inputs, session, opened, symbols):
        """核对日期和原范围。"""
        assert session == "2026-12-29" and opened.tzinfo
        assert set(inputs["day"]) <= set(symbols)
        return inputs["day"]

    def session_instruments(self, day):
        """仅选择开盘可用合约，另保留退选持仓。"""
        return [self.carried, *[k for k, passed in day.items() if passed]]


@pytest.mark.parametrize(
    "fault", ["", "digest", "duplicate", "outside", "holding", "ticket"]
)
def test_daily_symbols(tmp_path, fault):
    """保留老票，拒绝失去持仓和越过已签范围的当日请求。"""
    path = tmp_path / "day.json"
    path.write_text(json.dumps({"KEEP": True, "NEVER": False}))
    terms = dict(
        session="2026-12-29",
        opened="2026-12-29T14:30:00+00:00",
        revision=dict(
            symbols=["KEEP", "NEVER", "OLD"],
            inputs={
                "day": dict(
                    path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()
                )
            },
        ),
    )
    cp = dict(
        variables={"rule_state": {"carried": "OLD"}, "pos_data": {"OLD.SMART": 4}},
        tickets={"t": {"request": {"symbol": "FILLED"}}},
        symbols=["OLD.SMART", "FILLED.SMART"],
    )
    manifest = SimpleNamespace(
        symbols=("OLD", "KEEP", "NEVER", "FILLED", "SPARE"), strategy_parameters={}
    )
    if fault == "digest":
        path.write_text("{}")
    if fault == "duplicate":
        cp["variables"]["rule_state"]["carried"] = "KEEP"
    if fault == "outside":
        cp["variables"]["rule_state"]["carried"] = "SPARE"
    if fault == "holding":
        cp["variables"]["pos_data"]["NEVER.SMART"] = 1
    if fault == "ticket":
        cp["tickets"]["t"]["request"]["symbol"] = "MISSING"
    if fault:
        with pytest.raises((PermissionError, ValueError)):
            session_contracts(Daily, manifest, terms, cp)
    else:
        scope = session_contracts(Daily, manifest, terms, cp)
        assert scope == ("OLD", "FILLED", "KEEP")
        assert session_contracts(object, manifest, terms, cp) == manifest.symbols
