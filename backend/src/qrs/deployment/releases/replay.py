"""从数据池独立生成固定回放的逐时依据，发布、恢复和验账共用同一个输入合同。"""

import hashlib
import json
from math import isfinite
from numbers import Real

import pandas as pd

from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.data.research.input import frozen_feed_contract

_FIELDS = ("open", "high", "low", "close", "volume")


def _utc(value):
    """统一等价时区表示，禁止假定无时区时间的含义。"""
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        raise ValueError("固定回放需要带时区的原始时刻")
    return stamp.tz_convert("UTC").isoformat()


def _bar(row):
    """保持原生浮点精度，不以四舍五入或近似相等掩盖改价。"""
    if set(row) != set(_FIELDS) or any(
        isinstance(v, bool) or not isinstance(v, Real) or not isfinite(v)
        for v in row.values()
    ):
        raise ValueError("固定回放价格或成交量字段无效")
    return {k: float(row[k]) for k in _FIELDS}


def _digest(decision):
    """规范化真实消费的价格、时钟和来源。模拟报价由独立执行合同核对。"""
    features = dict(decision["features"])
    features["bars"] = {s: _bar(row) for s, row in features["bars"].items()}
    if "source_bars" in features:
        rows = []
        for raw in features["source_bars"]:
            row = dict(raw)
            for k in ("timestamp", "bar_start", "bar_end", "available_at"):
                row[k] = _utc(row[k])
            rows.append(row)
        features["source_bars"] = sorted(
            rows, key=lambda r: (r["timestamp"], r["symbol"])
        )
    value = dict(
        input_version=decision["input_version"],
        available_at=_utc(decision["available_at"]),
        signal_at=_utc(decision["signal_at"]),
        features=features,
        model_digests=list(decision.get("model_digests", [])),
    )
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def replay_proof(settings, data, parameters):
    """从精确版本重读全窗口，按收盘确认时刻逐组冻结，包括预热期间。"""
    version = data["feed_id"] + "@" + data["revision"]
    definition, _ = frozen_feed_contract(settings, version, require_research=False)
    frame = read_feed_frame(
        DataIndex(settings),
        data["feed_id"],
        data["revision"],
        symbols=data["symbols"],
        start=data["start"],
        end_exclusive=data["end_exclusive"],
    )
    symbols = data["symbols"]
    source = None
    if definition.calendar == "24/7" and definition.topic == "spot":
        from qrs.experiment.backtest.engines.vnpy.continuous import confirmed_bars

        frame["symbol"] = "BINANCE:spot:" + frame.symbol
        symbols = sorted(frame.symbol.unique())
        source = frame
        frame = confirmed_bars(
            source,
            start=data["start"],
            end=data["end_exclusive"],
            frequency=parameters["frequency"],
            symbols=symbols,
            as_of=pd.Timestamp(data["end_exclusive"], tz="UTC"),
        )
    elif definition.frequency != "1d" or definition.calendar != "XNYS":
        raise ValueError("固定行情回放暂未验证该场所的时钟或周期")
    proof = []
    for at, group in frame.groupby("available_at", sort=True):
        if (
            len(group) != len(symbols)
            or set(group.symbol) != set(symbols)
            or group.timestamp.nunique() != 1
        ):
            raise ValueError("固定回放原件缺少完整同步行情")
        at = pd.Timestamp(at)
        features = {"bars": group.set_index("symbol")[list(_FIELDS)].to_dict("index")}
        if source is not None:
            batch = source.loc[
                (source.timestamp >= group.timestamp.iloc[0]) & (source.timestamp < at)
            ]
            features["source_bars"] = json.loads(
                batch.to_json(orient="records", date_format="iso", double_precision=15)
            )
        elif group.timestamp.iloc[0] != at:
            raise ValueError("固定日线回放的收盘与可知时刻不符")
        decision = dict(
            features=features,
            input_version=version,
            available_at=at,
            signal_at=at + pd.Timedelta(seconds=1),
        )
        proof.append({"available_at": _utc(at), "sha256": _digest(decision)})
    if not proof:
        raise ValueError("固定回放依据为空")
    return proof


def check_input(proof, index, payload):
    """拒绝错序、缺列、未声明特征和同版本下的内容替换。"""
    if index >= len(proof):
        raise ValueError("固定回放输入超出冻结区间")
    expected = proof[index]
    try:
        actual = _digest(payload["decision"])
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"固定回放第 {index + 1} 条输入无效") from exc
    if actual != expected["sha256"]:
        raise ValueError(
            f"固定回放第 {index + 1} 条与原件不符，预期 {expected['available_at']}"
        )


def check_journal(proof, events, *, complete):
    """在恢复前核对已完成前缀，最终验账额外要求无缺尾和孤立完成记录。"""
    index = 0
    pending = None
    seen = set()
    for event in events:
        if event.kind == "deployment_input":
            identity = event.payload["event_id"]
            if (
                pending is not None
                or identity in seen
                or event.event_id != "input:" + identity
            ):
                raise ValueError("固定回放输入重复或中断")
            check_input(proof, index, event.payload)
            pending = identity
            seen.add(identity)
        elif event.kind == "deployment_complete":
            if (
                pending is None
                or event.payload["event_id"] != pending
                or event.event_id != "complete:" + pending
            ):
                raise ValueError("固定回放完成记录与输入不匹配")
            pending = None
            index += 1
    if pending is not None or (complete and index != len(proof)):
        raise ValueError(f"固定回放输入不完整，已完成 {index}/{len(proof)}")
    return index
