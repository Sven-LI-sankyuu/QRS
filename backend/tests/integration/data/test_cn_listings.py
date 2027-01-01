"""用合成目录、日报和成分原件核对市场范围、日期、精度和版本。"""

import io
import json
import re
import zipfile
from datetime import UTC, datetime
from decimal import Decimal

import openpyxl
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


def test_sse_daily_totals_preserve_the_published_precision():
    """只核对主板 A 股和科创板，不把 B 股或市场合计重复加入。"""
    main = dict(
        PRODUCT_CODE="01",
        TRADE_DATE="20261222",
        LIST_NUM="12",
        TRADE_VOL="1.2",
        TRADE_AMT="37.21",
    )
    star = dict(main, PRODUCT_CODE="03", LIST_NUM="8")
    report = dict(sqlId="COMMON_SSE_SJ_GPSJ_CJGK_MRGK_C", isPagination="false")
    day = "2026-12-22"
    result = sse.normalize_daily_totals(
        dict(report, result=[star, dict(main, PRODUCT_CODE="02"), main]), day
    )
    assert result.board.tolist() == ["主板A股", "科创板"]
    assert result.listed_count.tolist() == [12, 8]
    assert result.volume.tolist() == [120_000_000] * 2
    assert result.turnover_cny.tolist() == [Decimal("3721000000")] * 2
    assert (
        result.turnover_step_cny.tolist()
        == result.volume_step.tolist()
        == [1_000_000] * 2
    )
    for bad in [
        [main],
        [main, star, star],
        [main, dict(star, TRADE_DATE="20261221")],
        [main, dict(star, TRADE_VOL="-")],
        [main, dict(star, TRADE_AMT="1.234")],
    ]:
        with pytest.raises(ValueError, match="SSE_TOTAL_"):
            sse.normalize_daily_totals(dict(report, result=bad), day)


def test_szse_daily_totals_check_the_edition_components_and_units():
    """合计含 B 股，返回两块 A 股。分类网页截位，工作簿精确到分。"""
    day = "2026-12-22"
    labels = ["股票", "主板A股", "主板B股", "创业板A股"]
    counts = ["6", "3", "1", "2"]
    amounts = ["4,000,001.01", "1,980,000.01", "10,000.00", "2,010,001.00"]
    page = [
        dict(lbmc="&nbsp;" + name, zqsl=count, cjje=display)
        for name, count, display in zip(
            labels, counts, ["0.04", "0.01", "0.00", "0.02"], strict=True
        )
    ]
    meta = dict(
        tabkey="tab1",
        catalogid="1803_sczm",
        name="证券类别统计",
        pagesize=-1,
        subname=day,
        cols={"zqsl": "数量<br>(只)", "cjje": "成交金额<br>(亿元)"},
    )

    def workbook(rows, unit="元"):
        """构造含指定精度和证券类别的工作簿。"""
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = meta["name"]
        sheet.append(["证券类别", "数量(只)", f"成交金额({unit})"])
        for row in rows:
            sheet.append(row)
        buf = io.BytesIO()
        book.save(buf)
        return buf.getvalue()

    rows = list(zip(labels, counts, amounts, strict=True))
    raw = workbook(rows)
    report = [dict(metadata=meta, data=page)]
    result = szse.normalize_daily_totals(raw, report, day)
    assert list(result.itertuples(index=False, name=None)) == [
        (day, "主板A股", 3, Decimal("1980000.01"), Decimal("0.01")),
        (day, "创业板A股", 2, Decimal("2010001.00"), Decimal("0.01")),
    ]
    for data, payload, query in [
        (raw, report, "2026-12-21"),
        (raw, report * 2, day),
        (raw, [dict(metadata=meta, data=page + [page[0]])], day),
        (
            raw,
            [
                dict(
                    metadata=meta,
                    data=[*page[:1], dict(page[1], cjje="0.02"), *page[2:]],
                )
            ],
            day,
        ),
        (workbook(rows, "万元"), report, day),
        (workbook(rows[1:]), report, day),
        (workbook(rows + [rows[0]]), report, day),
        (workbook([("股票", "6", "4,000,001.00"), *rows[1:]]), report, day),
    ]:
        with pytest.raises(ValueError, match="SZSE_TOTAL_"):
            szse.normalize_daily_totals(data, payload, query)


def test_hs300_preserves_update_date_and_rejects_mixed_constituents():
    """验证周度名单的查询日、更新日和证券集合，不制造生效时间或权重。"""
    from zlib import crc32

    from qrs.data.sources.cn.baostock.members import END, normalize_hs300

    def message(rows, requested):
        """从合成名单生成合法长度和校验和的 62 号响应。"""
        text = "\x01".join(
            [
                "0",
                "success",
                "query_hs300_stocks",
                "anonymous",
                "1",
                "2000",
                json.dumps({"record": rows}, ensure_ascii=False),
                requested,
                "updateDate, code, code_name",
            ]
        )
        body = (f"00.9.10\x0162\x01{len(text):010d}" + text).encode()
        return body + b"\x01" + str(crc32(body)).encode() + END

    requested, updated = "2026-12-11", "2026-12-07"
    rows = [[updated, f"sh.{600000 + i}", "合成"] for i in range(300)]
    raw = message(rows, requested)
    frame = normalize_hs300(raw, requested)
    assert frame.source_update_date.unique().tolist() == [updated]
    assert frame.requested_date.unique().tolist() == [requested]
    assert frame.source_code.tolist() == [row[1] for row in rows]
    for wrong in [
        message(rows[:-1], requested),
        message([*rows[:-1], rows[0]], requested),
        message([*rows[:-1], [requested, *rows[-1][1:]]], requested),
        message([["2026-12-14", *row[1:]] for row in rows], requested),
        message(rows, updated),
        raw[:-1],
        raw.replace(b"sh.600000", b"sh.600300"),
    ]:
        with pytest.raises(ValueError, match="BAO_"):
            normalize_hs300(wrong, requested)


def test_baostock_requires_the_terminal_page_and_bound_date():
    """重现续页超时仍留下四千行，协议成功码不能代替末页。"""
    from zlib import crc32

    from qrs.data.sources.cn.baostock.members import END, normalize_members

    def page(number, count=2000, day="2026-12-22"):
        """合成与消息长度和校验和一致的匿名目录报文。"""
        rows = [
            [f"sh.{600000 + (number - 1) * 2000 + i}", "1", "合成"]
            for i in range(count)
        ]
        message = "\x01".join(
            [
                "0",
                "success",
                "query_all_stock",
                "anonymous",
                str(number),
                "2000",
                json.dumps({"record": rows}, ensure_ascii=False),
                day,
                "code,tradeStatus,code_name",
            ]
        )
        body = (f"00.9.10\x0136\x01{len(message):010d}" + message).encode()
        return body + b"\x01" + str(crc32(body)).encode() + END

    day = "2026-12-22"
    pages = [page(1), page(2)]
    for wrong in [
        [],
        pages,
        [*pages, page(2, 1)],
        [*pages, page(3, 1, "2026-12-21")],
        [*pages, page(3, 1)[:-1]],
        [*pages, page(3, 1).replace(b"604000", b"604001")],
    ]:
        with pytest.raises(ValueError, match="BAO_"):
            normalize_members(wrong, day)
    assert len(normalize_members([*pages, page(3, 1)], day)) == 4001


def test_terminated_directories_require_full_counts_and_valid_intervals():
    """退市目录独立验证两市总数，不将当日活跃名单用于补缺。"""
    item = dict(
        STOCK_TYPE="1",
        STATE_CODE="3",
        NUM="1",
        A_STOCK_CODE="600001",
        COMPANY_ABBR="合成",
        LIST_DATE="20000104",
        DELIST_DATE="20170214",
    )
    payload = dict(pageHelp=dict(total=1, pageNo=1, pageCount=1), result=[item])
    assert sse.normalize_delisted(payload, "1").delisted_at.tolist() == ["2017-02-14"]
    with pytest.raises(ValueError, match="SSE_EXIT"):
        sse.normalize_delisted(payload, "8")
    item["DELIST_DATE"] = item["LIST_DATE"]
    with pytest.raises(ValueError, match="INTERVAL"):
        sse.normalize_delisted(payload, "1")
    meta = dict(
        catalogid="1793_ssgs",
        name="终止上市",
        tabkey="tab2",
        pageno=1,
        pagecount=1,
        recordcount=1,
        pagesize=20,
    )
    report = dict(
        metadata=meta,
        data=[dict(zqdm="000001", zqjc="合成", ssrq="2000-01-04", zzrq="2017-02-14")],
    )
    assert szse.normalize_delisted([[report]]).symbol.tolist() == ["000001.SZSE"]
    meta["recordcount"] = 2
    with pytest.raises(ValueError, match="SZSE_EXIT"):
        szse.normalize_delisted([[report]])


def test_baostock_raw_bars_require_original_date_and_suspension_evidence():
    """验证原价和收盘估值分离，停牌成交、截断、错日和复权混批均拒绝。"""
    import zlib

    from qrs.data.sources.cn.baostock.daily import normalize_daily
    from qrs.data.sources.cn.baostock.members import END

    day = "2026-12-22"
    columns = "date,code,open,high,low,close,volume,amount,adjustflag,tradestatus,isST"
    rows = [
        [day, "sh.600001", "10", "11", "9", "10", "100", "1000", "3", "1", "0"],
        [day, "sz.000001", "9", "9", "9", "9", "", "", "3", "0", "1"],
    ]

    def packet():
        """独立生成单日协议报文。"""
        data = "\x01".join(
            [
                "0",
                "success",
                "query_daily_history_k_AStock",
                "anonymous",
                json.dumps({"record": rows}),
                columns,
            ]
        )
        blob = zlib.compress(data.encode())
        return (
            b"00.9.10\x0199\x01"
            + f"{len(blob):010}".encode()
            + blob
            + b"\x01123\n"
            + END
        )

    table = normalize_daily(packet(), day)
    assert table.trade_close.isna().tolist() == [False, True]
    assert table.iloc[1].close == 9 and table.iloc[0].volume == 100
    with pytest.raises(ValueError, match="BAO_DAILY_FRAME"):
        normalize_daily(packet()[:-1], day)
    with pytest.raises(ValueError, match="BAO_DAILY_IDENTITY"):
        normalize_daily(packet(), "2026-12-23")
    rows[1][6] = "100"
    with pytest.raises(ValueError, match="BAO_DAILY_VALUES"):
        normalize_daily(packet(), day)
    rows[0][8] = "2"
    with pytest.raises(ValueError, match="BAO_DAILY_IDENTITY"):
        normalize_daily(packet(), day)
