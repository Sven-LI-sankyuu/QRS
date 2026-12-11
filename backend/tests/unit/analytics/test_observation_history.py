"""核对历史列读取的经济事实与索引损坏拒绝行为。"""

import json
import math
import random
import struct

import pyarrow as pa
import pytest

from qrs.deployment.observation.observation_history import _decode_history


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
