"""用微型成对二进制与可中断HTTP验证整包、日期及有据续传。"""

import io
import struct
import zipfile
from datetime import UTC, datetime

import pytest
import requests

from qrs.config import Settings
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.data.pipelines import snapshot_collection
from qrs.data.sources.cn.tdx import daily_package as tdx


def package(day="261201", *, missing=False, invalid_index=False):
    """构造三个独立代码、目录映射及未经单位换算的原始值。"""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for market, code in [("sh", "600000"), ("sz", "000001"), ("bj", "920001")]:
            if missing and market == "bj":
                continue
            codes, data = bytearray(150), bytearray(512)
            codes[:6] = code.encode()
            struct.pack_into("<H", codes, 32, int(invalid_index))
            struct.pack_into("<I", data, 0, 123)
            struct.pack_into("<5d", data, 4, 9.0, 10.0, 12.0, 8.0, 11.0)
            struct.pack_into("<Q8xd", data, 56, 1234567, 9876543.0)
            archive.writestr(market + day + ".cod", codes)
            archive.writestr(market + day + ".md1", data)
    return stream.getvalue()


@pytest.mark.parametrize("damage", ["missing", "date", "index"])
def test_package_integrity_and_business_date(damage):
    """缺市场、错日期及目录越界均不得作为完整观察。"""
    raw = package(
        day="261202" if damage == "date" else "261201",
        missing=damage == "missing",
        invalid_index=damage == "index",
    )
    with pytest.raises(ValueError, match="TDX_"):
        tdx.normalize_package(raw, "2026-12-01")


class FixedDatetime(datetime):
    """在后一天获取历史日期报告，验证事件日和取得时刻分离。"""

    @classmethod
    def now(cls, tz=None):
        """返回明确的实际取得时间。"""
        return datetime(2026, 12, 2, 8, tzinfo=UTC)


class Response:
    """带范围和可中断流的模拟传输响应。"""

    def __init__(self, raw, headers, *, status=200, fail=False):
        """保存头、字节和注入的首次连接错误。"""
        self.raw, self.headers, self.status_code, self.fail = raw, headers, status, fail

    def __enter__(self):
        """进入响应。"""
        return self

    def __exit__(self, *args):
        """不持有网络资源。"""

    def raise_for_status(self):
        """本例HTTP状态始终有效。"""

    def iter_content(self, size):
        """仅首轮中断，后续只返回被请求的残余字节。"""
        if self.fail:
            yield self.raw[:100]
            raise requests.ConnectionError("synthetic interrupted transfer")
        yield self.raw


class Client:
    """用明确ETag与Content-Range验收同一资源续传。"""

    def __init__(self, raw, interrupt):
        """初始化完整资源及请求记录。"""
        self.raw, self.interrupt, self.calls = raw, interrupt, []

    def __enter__(self):
        """进入会话。"""
        return self

    def __exit__(self, *args):
        """没有外部资源。"""

    def head(self, url, **kwargs):
        """声明固定大小、强ETag和范围能力。"""
        self.calls.append(("HEAD", {}))
        return Response(
            b"",
            {
                "Content-Length": str(len(self.raw)),
                "ETag": '"fixture"',
                "Accept-Ranges": "bytes",
            },
        )

    def get(self, url, *, headers, **kwargs):
        """首次失败后第二次须从第100字节续传。"""
        self.calls.append(("GET", headers))
        offset = (
            int(headers["Range"].split("=")[1].split("-")[0])
            if "Range" in headers
            else 0
        )
        response_headers = (
            {"Content-Range": f"bytes {offset}-{len(self.raw) - 1}/{len(self.raw)}"}
            if offset
            else {}
        )
        fail, self.interrupt = self.interrupt, False
        return Response(
            self.raw[offset:],
            response_headers,
            status=206 if offset else 200,
            fail=fail,
        )


@pytest.mark.parametrize("interrupt", [False, True])
def test_date_report_zero_repeat_and_safe_resume(tmp_path, monkeypatch, interrupt):
    """只发布完整整包，续传保留原字节，日期不被实际获取日覆盖。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    client = Client(package(), interrupt)
    monkeypatch.setattr(tdx, "build_http_session", lambda *args: client)
    for module in (snapshot_collection, tdx):
        monkeypatch.setattr(module, "datetime", FixedDatetime)
    if interrupt:
        with pytest.raises(requests.ConnectionError):
            tdx.collect_package(settings, "2026-12-01")
        assert not DataIndex(settings)._rows(
            "SELECT * FROM feed_revisions WHERE feed_id=?", (tdx.FEED_ID,)
        )
    result = tdx.collect_package(settings, "2026-12-01")
    assert result["added_rows"] == 3
    before = len(client.calls)
    assert tdx.collect_package(settings, "2026-12-01")["requests"] == 0
    assert len(client.calls) == before == (4 if interrupt else 2)
    if interrupt:
        assert client.calls[-1][1]["Range"] == "bytes=100-"
        assert client.calls[-1][1]["If-Range"] == '"fixture"'
    row = feed_version(DataIndex(settings), tdx.FEED_ID, result["revision"])
    assert row["start"] == "2026-12-01" and row["end_exclusive"] == "2026-12-02"
    frame = read_feed_frame(
        DataIndex(settings),
        tdx.FEED_ID,
        result["revision"],
        symbols=["sh600000", "sz000001", "bj920001"],
        start="2026-12-01",
        end_exclusive="2026-12-02",
    )
    assert set(frame.source_business_date) == {"2026-12-01"}
    assert frame.available_at.eq("2026-12-02T08:00:00Z").all()
    assert frame.source_quantity.tolist() == [1234567] * 3
    assert frame.source_amount.tolist() == [9876543.0] * 3
    assert set(frame.security_type) == {"unverified"}


def test_package_read_scope_excludes_other_markets_and_raw_paths(tmp_path, monkeypatch):
    """全包采集后缩小读权，默认预览只返回获准证券且不泄漏原件路径。"""
    from qrs.data.query.data_feeds import DataFeedQuery
    from qrs.io import write_yaml

    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    client = Client(package(), False)
    monkeypatch.setattr(tdx, "build_http_session", lambda *args: client)
    for module in (snapshot_collection, tdx):
        monkeypatch.setattr(module, "datetime", FixedDatetime)
    tdx.collect_package(settings, "2026-12-01")
    write_yaml(
        settings.config_root / "data/access.yaml",
        dict(feeds={tdx.FEED_ID: dict(symbols=["sh600000"])}),
    )
    view = DataFeedQuery(settings, DataIndex(settings)).detail(tdx.FEED_ID)
    assert view["subjects"]["items"] == ["sh600000"]
    assert view["sample"][0]["symbol"] == "sh600000"
    for hidden in ("sz000001", "bj920001", "raw_path", "source_evidence/"):
        assert hidden not in str(view)
    with pytest.raises(PermissionError):
        tdx.collect_package(settings, "2026-12-01")
