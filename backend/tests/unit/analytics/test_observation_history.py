"""核对历史列读取的经济事实与索引损坏拒绝行为。"""

import json
import math
import random
import struct
from types import SimpleNamespace

import pyarrow as pa
import pytest

from qrs.deployment.observation.observation_history import (
    _decode_history,
    append_history,
)
from qrs.deployment.query.deployment_history import DeploymentHistoryQuery


@pytest.mark.parametrize("kind", ["events", "snapshots"])
def test_review_identity_tracks_only_visible_history(tmp_path, kind):
    """新观察追加不影响旧复盘，已选正文变化或损坏则不能命中原缓存。"""
    query = DeploymentHistoryQuery(SimpleNamespace(storage_root=tmp_path))
    query.registry.bounded = lambda _: SimpleNamespace(end_exclusive=None)
    root = query.root / "demo" / "history"
    path = root / "2026-12-22" / f"{kind}.parquet"
    at = "2026-12-22T10:00:00+00:00"
    view = dict(
        source_watermarks={"run": {"sequence": 1}}, snapshot_digests=[], generated_at=at
    )
    row = dict(
        row_key="first",
        source_run_id="run",
        source_sequence=1,
        observed_at=at,
        at=at,
        payload={"quantity": 1},
    )
    append_history(path, [row])
    key, rows = query._select_history("demo", kind, view)
    assert rows == [row]

    second = dict(row, row_key="second", source_sequence=2)
    late = dict(row, row_key="late", observed_at="2026-12-22T10:01:00+00:00")
    append_history(path, [second, late])
    append_history(
        root / "2026-12-23" / path.name,
        [dict(second, row_key="third", source_sequence=3)],
    )
    assert query._select_history("demo", kind, view) == (key, rows)
    newer = dict(view, source_watermarks={"run": {"sequence": 2}})
    new_key, new_rows = query._select_history("demo", kind, newer)
    assert new_key != key and new_rows == [row, second]

    path.unlink()
    changed = dict(row, payload={"quantity": 2})
    append_history(path, [changed])
    corrected, selected = query._select_history("demo", kind, view)
    assert corrected != key and selected == [changed]
    path.write_bytes(b"truncated")
    with pytest.raises(pa.ArrowInvalid):
        query._select_history("demo", kind, view)


def test_history_preserves_payload_values_and_extra_columns():
    """正文数值、嵌套持仓和顺序保持原样，不把索引列混入事实。"""
    expected = [
        {
            "row_key": "a",
            "source_sequence": 1,
            "equity": 123.45678901234567,
            "positions": [{"symbol": "TEST", "quantity": 3}],
        },
        {"row_key": "b", "source_sequence": 2, "equity": None, "positions": []},
    ]
    table = pa.Table.from_pylist(
        [
            {
                "row_key": row["row_key"],
                "source_sequence": row["source_sequence"],
                "payload": json.dumps(row),
                "unrelated": "index-only",
            }
            for row in expected
        ]
    )
    assert _decode_history(table) == expected


@pytest.mark.parametrize(
    "field,value",
    [
        ("row_key", "wrong"),
        ("source_sequence", 99),
        ("instrument_id", "OTHER"),
    ],
)
def test_history_rejects_each_index_mismatch(field, value):
    """三个索引身份分别遭到改写时，读取都明确失败。"""
    row = {"row_key": "a", "source_sequence": 1, "instrument_id": "TEST"}
    table = pa.Table.from_pylist([{**row, field: value, "payload": json.dumps(row)}])
    with pytest.raises(ValueError, match="索引与正文不一致"):
        _decode_history(table)


def test_history_json_preserves_float_bits_and_integer_precision():
    """独立标准解析器核对金额的二进制位、宽整数、空值及嵌套文本。"""
    generator = random.Random(15)
    numbers = [0.0, -0.0, 5e-324, 1.7976931348623157e308, 123.45678901234567]
    while len(numbers) < 2000:
        value = struct.unpack("d", generator.getrandbits(64).to_bytes(8, "little"))[0]
        if math.isfinite(value):
            numbers.append(value)
    row = dict(
        row_key="数字",
        source_sequence=2**63 - 1,
        amounts=numbers,
        details=[None, True, "中文", 2**64, 10**100],
    )
    payload = json.dumps(row, ensure_ascii=False)
    decoded = _decode_history(
        pa.Table.from_pylist(
            [
                dict(
                    row_key=row["row_key"],
                    source_sequence=row["source_sequence"],
                    payload=payload,
                )
            ]
        )
    )[0]
    assert decoded == json.loads(payload)
    assert [struct.pack("d", n) for n in decoded["amounts"]] == [
        struct.pack("d", n) for n in numbers
    ]


@pytest.mark.parametrize(
    "payload",
    [
        '{"row_key":',
        '{"row_key":"a","source_sequence":1} {}',
        '{"row_key":"a","source_sequence":1} trailing',
    ],
)
def test_history_json_rejects_incomplete_or_trailing_content(payload):
    """不接受截断正文及尾部附加内容，避免把部分解析当成完整事实。"""
    table = pa.Table.from_pylist(
        [dict(row_key="a", source_sequence=1, payload=payload)]
    )
    with pytest.raises(ValueError):
        _decode_history(table)


def test_history_result_isolates_slow_keys_and_retries_failures():
    """慢查询只阻塞相同身份；失败后允许重试，命中不再重复计算。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from qrs.deployment.query.trading_history import TradingHistory

    history = TradingHistory()
    started, release = Event(), Event()

    def slow():
        """用显式事件控制计算顺序，不依赖机器速度。"""
        started.set()
        assert release.wait(10)
        return "verified"

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(history.result, ("prices",), slow)
        try:
            assert started.wait(5)
            duplicate = pool.submit(history.result, ("prices",), lambda: "duplicate")
            other = pool.submit(history.result, ("status",), lambda: "ready")
            assert other.result(timeout=5) == "ready"
        finally:
            release.set()
        assert first.result() == duplicate.result() == "verified"

    with pytest.raises(ValueError):
        history.result(("pending",), lambda: int("invalid"))
    assert history.result(("pending",), lambda: 42) == 42
