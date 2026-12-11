"""独立核对采样索引的首尾、极值、缺口及原报告点合同。"""

from datetime import UTC, datetime, timedelta

import pytest

from qrs.notifications.reports import (
    ReportLinePoint,
    sample_point_indexes,
    sample_points,
)


@pytest.mark.parametrize("gap,expected", [(False, [0, 1, 38, 39]), (True, [0, 14, 39])])
def test_sampling_keeps_endpoints_and_real_gaps(gap, expected):
    """一个完整桶存在缺口时保留缺口，连续单调值保留桶内两端。"""
    values = list(range(40))
    if gap:
        values[14] = None
    assert sample_point_indexes(values, 12) == expected
    points = [
        ReportLinePoint(
            at=(
                datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index)
            ).isoformat(),
            value=value,
        )
        for index, value in enumerate(values)
    ]
    assert [points.index(point) for point in sample_points(points, 12)] == expected


def test_sampling_keeps_global_extremes_and_short_sequences():
    """显式保留全局极值，短序列返回完整原件；非法上限直接失败。"""
    values = [0.0] * 40
    values[7], values[25] = 100.0, -100.0
    assert sample_point_indexes(values, 12) == [0, 7, 25, 39]
    points = [ReportLinePoint(at="2026-01-01T00:00:00+00:00", value=None)]
    assert sample_points(points, 12) is points
    assert sample_point_indexes([], 12) == []
    with pytest.raises(ValueError):
        sample_point_indexes(values, 11)
    for value in (float("inf"), float("nan")):
        with pytest.raises(ValueError, match="有限"):
            sample_point_indexes([value], 12)
