"""用多页合成明细验证报告日期、缺页拒绝、金额空值与只读复用。"""

import json
from datetime import UTC, datetime

import pytest

from qrs.config import Settings
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines import snapshot_collection
from qrs.data.sources.cn.sse import margin


class FixedDatetime(datetime):
    """历史报告在下一天实际取得。"""

    @classmethod
    def now(cls, tz=None):
        """返回北京时间下一日盘后。"""
        return datetime(2026, 12, 2, 8, tzinfo=UTC)


class Response:
    """持有JSON原件的受控响应。"""

    def __init__(self, payload):
        """保存完整原件。"""
        self.content = json.dumps(payload).encode()

    def __enter__(self):
        """进入响应。"""
        return self

    def __exit__(self, *args):
        """没有外部资源。"""

    def raise_for_status(self):
        """受控HTTP成功。"""


class Client:
    """两页共三条，包含股票以外产品及空融券金额。"""

    def __init__(self, mode):
        """设置故障并保留请求次数。"""
        self.mode, self.calls = mode, []

    def __enter__(self):
        """进入会话。"""
        return self

    def __exit__(self, *args):
        """没有网络。"""

    def get(self, url, *, params, **kwargs):
        """仅末页注入错日、缺页、重复或金额异常。"""
        self.calls.append(params)
        page = params["pageHelp.pageNo"]
        codes = ["510050", "600000"] if page == 1 else ["600001"]
        if page == 2 and self.mode == "missing":
            codes = []
        if page == 2 and self.mode == "duplicate":
            codes = ["600000"]
        rows = [
            dict(
                stockCode=code,
                securityAbbr="合成证券",
                opDate="20261201",
                rzye=1000000000001,
                rzmre=2,
                rzche=0,
                rqyl=0,
                rqmcl=0,
                rqchl=0,
                rqylje=None,
            )
            for code in codes
        ]
        if page == 2 and self.mode == "date":
            rows[0]["opDate"] = "20261130"
        if page == 2 and self.mode == "value":
            rows[0]["rzye"] = -1
        return Response(
            dict(
                detailsDate="20261201",
                tabType="mxtype",
                result=rows,
                pageHelp=dict(total=3, pageNo=page, pageSize=2, pageCount=2),
            )
        )


@pytest.mark.parametrize("mode", ["ok", "missing", "duplicate", "date", "value"])
def test_complete_report_date_nulls_and_zero_repeat(tmp_path, monkeypatch, mode):
    """完整批次独立发布，任何末页错误均无版本，历史时间不倒填。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    client = Client(mode)
    monkeypatch.setattr(margin, "PAGE_SIZE", 2)
    monkeypatch.setattr(margin, "build_http_session", lambda *args: client)
    for module in (margin, snapshot_collection):
        monkeypatch.setattr(module, "datetime", FixedDatetime)
    if mode != "ok":
        with pytest.raises(ValueError, match="SSE_MARGIN_"):
            margin.collect_margin(settings, "2026-12-01")
        assert not DataIndex(settings)._rows(
            "SELECT * FROM feed_revisions WHERE feed_id=?", (margin.FEED_ID,)
        )
        return
    result = margin.collect_margin(settings, "2026-12-01")
    assert result["added_rows"] == 3 and result["requests"] == 2
    assert margin.collect_margin(settings, "2026-12-01")["requests"] == 0
    assert len(client.calls) == 2
    frame = read_feed_frame(
        DataIndex(settings),
        margin.FEED_ID,
        result["revision"],
        symbols=["510050.SSE", "600000.SSE", "600001.SSE"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
    )
    assert frame.securities_lending_balance_amount.isna().all()
    assert frame.source_securities_lending_quantity.eq(0).all()
    assert frame.financing_balance.eq(1000000000001).all()
    assert frame.available_at.eq("2026-12-02T08:00:00Z").all()
    assert set(frame.source_business_date) == {"2026-12-01"}
