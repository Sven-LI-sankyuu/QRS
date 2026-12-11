"""核对历史列读取的经济事实与索引损坏拒绝行为。"""

import json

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
