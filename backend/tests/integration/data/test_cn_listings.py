"""用独立合成目录与坏维度工作簿验收交易所现行观察，不依赖真实临时文件。"""

import io
import json
import re
import zipfile
from datetime import UTC, datetime

import pytest

from qrs.config import Settings
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines import snapshot_collection
from qrs.data.research.input import frozen_feed_contract
from qrs.data.sources.cn.sse import listings as sse
from qrs.data.sources.cn.szse import listings as szse
from qrs.io import write_yaml


class FixedDatetime(datetime):
    """让采集与原件时钟同属一个已知观察日。"""

    @classmethod
    def now(cls, tz=None):
        """返回北京时间16点。"""
        return datetime(2026, 12, 1, 8, tzinfo=UTC)


class Response:
    """持有原始响应字节的受控HTTP结果。"""

    def __init__(self, content):
        """保存未经解析的正文。"""
        self.content = content

    def __enter__(self):
        """进入请求上下文。"""
        return self

    def __exit__(self, *args):
        """不持有外部连接。"""

    def raise_for_status(self):
        """受控响应HTTP成功。"""


class Client:
    """根据所需协议返回固定原件，精确记录实际请求。"""

    def __init__(self, mode="ok", workbook=None):
        """设置故障与完整工作簿。"""
        self.mode, self.workbook, self.calls = mode, workbook, []

    def __enter__(self):
        """进入会话。"""
        return self

    def __exit__(self, *args):
        """没有网络资源。"""

    def get(self, url, *, params, **kwargs):
        """在第二板块或末次元数据中注入完整性故障。"""
        self.calls.append((url, params))
        if "sseQuery" in url:
            kind = params["STOCK_TYPE"]
            code = "600000" if kind == "1" else "689009"
            row = dict(
                A_STOCK_CODE=code,
                STOCK_TYPE=kind,
                LIST_DATE="20100104",
                NUM="1",
                SEC_NAME_CN="合成证券",
                FULL_NAME="合成公司",
                COMPANY_CODE=code,
                STATE_CODE="2",
                STATE_CODE_STOCK="4",
                DELIST_DATE="-",
            )
            total = 2 if self.mode == "missing" and kind == "8" else 1
            return Response(
                json.dumps(dict(result=[row], pageHelp=dict(total=total))).encode()
            )
        if not url.endswith("/data"):
            return Response(self.workbook)
        total = 3 if self.mode == "changed" and len(self.calls) == 3 else 2
        data = [
            dict(
                agdm="000001",
                agjc="<a><u>合成甲</u></a>",
                agssrq="2000-01-04",
                bk="主板",
            ),
            dict(agdm="300001", agjc="<a>合成乙</a>", agssrq="2010-01-04", bk="创业板"),
        ]
        return Response(
            json.dumps(
                [
                    dict(
                        metadata=dict(
                            tabkey="tab1",
                            recordcount=total,
                            pageno=1,
                            pagesize=20,
                            subname="2026-12-01 ",
                        ),
                        data=data,
                    )
                ]
            ).encode()
        )


def settings_with_clock(tmp_path, monkeypatch):
    """配置隔离存储及相同的三处采集时钟。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    for module in (snapshot_collection, sse, szse):
        monkeypatch.setattr(module, "datetime", FixedDatetime)
    return settings


@pytest.mark.parametrize("mode", ["ok", "missing", "limited"])
def test_sse_complete_directory_and_limits(tmp_path, monkeypatch, mode):
    """两板齐全才发布，只读历史可复用；受限许可在首请求前拒绝。"""
    settings = settings_with_clock(tmp_path, monkeypatch)
    client = Client(mode)
    monkeypatch.setattr(sse, "build_http_session", lambda *args: client)
    if mode == "limited":
        write_yaml(
            settings.config_root / "data/access.yaml",
            dict(feeds={sse.FEED_ID: dict(symbols=["600000.SSE"])}),
        )
    if mode != "ok":
        with pytest.raises((ValueError, PermissionError)):
            sse.collect_listing(settings, "2026-12-01")
        assert len(client.calls) == (0 if mode == "limited" else 2)
        assert not DataIndex(settings)._rows(
            "SELECT * FROM feed_revisions WHERE feed_id=?", (sse.FEED_ID,)
        )
        return
    first = sse.collect_listing(settings, "2026-12-01")
    assert first["requests"] == 2
    assert sse.collect_listing(settings, "2026-12-01")["revision"] == first["revision"]
    assert len(client.calls) == 2
    frame = read_feed_frame(
        DataIndex(settings),
        sse.FEED_ID,
        first["revision"],
        symbols=["600000.SSE", "689009.SSE"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
    )
    assert frame.source_listing_type.tolist() == ["1", "8"]
    assert frame.listing_date.tolist() == ["2010-01-04", "2010-01-04"]
    with pytest.raises(ValueError, match="research"):
        frozen_feed_contract(settings, sse.FEED_ID + "@" + first["revision"])
    with pytest.raises(ValueError, match="历史状态"):
        sse.collect_listing(settings, "2026-11-30")
    assert len(client.calls) == 2


def workbook(*, bad_dimension=False, missing=False):
    """构造完整名录；坏维度重现官方工作簿只声明A1的情形。"""
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "A股列表"
    sheet.append(["A股代码", "A股简称", "A股上市日期", "公司全称", "板块"])
    sheet.append(["000001", "合成甲", "2000-01-04", "合成甲公司", "主板"])
    if not missing:
        sheet.append(["300001", "合成乙", "2010-01-04", "合成乙公司", "创业板"])
    stream = io.BytesIO()
    book.save(stream)
    if not bad_dimension:
        return stream.getvalue()
    changed = io.BytesIO()
    with zipfile.ZipFile(stream) as before, zipfile.ZipFile(changed, "w") as after:
        for entry in before.infolist():
            data = before.read(entry.filename)
            if entry.filename == "xl/worksheets/sheet1.xml":
                data = re.sub(rb'<dimension ref="[^"]+"', b'<dimension ref="A1"', data)
            after.writestr(entry, data)
    return changed.getvalue()


@pytest.mark.parametrize("mode", ["ok", "bad_dimension", "missing", "changed"])
def test_szse_workbook_is_complete_and_same_edition(tmp_path, monkeypatch, mode):
    """按实际工作簿核对全行，不能因错误维度或元数据变化虚报成功。"""
    settings = settings_with_clock(tmp_path, monkeypatch)
    client = Client(
        mode,
        workbook=workbook(
            bad_dimension=mode == "bad_dimension", missing=mode == "missing"
        ),
    )
    monkeypatch.setattr(szse, "build_http_session", lambda *args: client)
    if mode in {"missing", "changed"}:
        with pytest.raises(ValueError, match="SZSE_"):
            szse.collect_listing(settings, "2026-12-01")
        assert not DataIndex(settings)._rows(
            "SELECT * FROM feed_revisions WHERE feed_id=?", (szse.FEED_ID,)
        )
    else:
        result = szse.collect_listing(settings, "2026-12-01")
        row = feed_version(DataIndex(settings), szse.FEED_ID, result["revision"])
        assert row["row_count"] == row["subject_count"] == 2
        assert result["requests"] == 3
        assert szse.collect_listing(settings, "2026-12-01")["requests"] == 0
        with pytest.raises(ValueError, match="research"):
            frozen_feed_contract(settings, szse.FEED_ID + "@" + result["revision"])
    assert len(client.calls) == 3
