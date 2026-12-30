"""用独立源的历史扩容核对单源查询的结果与实际文件读取范围。"""

from pathlib import Path

import pytest
from support.feed_fixtures import FEED, publish, rows, settings_at

from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.index import ReadonlyDataIndex
from qrs.data.query.data_feeds import DataFeedQuery
from qrs.io import write_json


@pytest.mark.parametrize("unrelated_sources", [1, 10])
def test_detail_limits_candidates_before_opening_manifests(
    tmp_path, monkeypatch, unrelated_sources
):
    """无关源有多版历史时，详情仍与目录摘要一致且不打开其清单。"""
    settings = settings_at(tmp_path)
    publish(settings, rows())
    others = []
    for number in range(unrelated_sources):
        other = get_feed(FEED, settings).model_copy(
            update={"feed_id": f"fixture{number}.us_equity.1d.raw"}
        )
        others.append(other.feed_id)
        write_json(
            settings.config_root / f"data/feeds/{other.feed_id}.json",
            other.model_dump(mode="json"),
        )
        for symbol in ("X", "Y", "Z"):
            merge_feed(
                settings,
                other.feed_id,
                rows(symbol),
                other.contract(),
                eligibility="research",
            )
    query = DataFeedQuery(settings, ReadonlyDataIndex(settings))
    expected = next(item for item in query.list() if item["feed_id"] == FEED)
    opened, returned = [], []
    original_open, original_rows = Path.open, query.registry._rows

    def observe_file(path, *args, **kwargs):
        """保留所有校验，仅记录版本清单读取。"""
        if path.name == "manifest.json":
            opened.append(path)
        return original_open(path, *args, **kwargs)

    def observe_sql(sql, parameters=()):
        """记录SQL真正返回的版本，避免先取全库再在Python过滤。"""
        result = original_rows(sql, parameters)
        if "feed_revisions" in sql and not sql.startswith("PRAGMA"):
            returned.extend(result)
        return result

    monkeypatch.setattr(Path, "open", observe_file)
    monkeypatch.setattr(query.registry, "_rows", observe_sql)
    detail = query.detail(FEED)
    assert detail["current"] == expected
    assert detail["sample"][0]["close"] == 1.0
    assert all(not set(others).intersection(path.parts) for path in opened)
    assert all(item.get("feed_id") in (None, FEED) for item in returned)


def test_symbol_search_reads_current_sources_and_only_matching_history(
    tmp_path, monkeypatch
):
    """反查 A 时保留其他源的当前摘要，其他源无关历史不会解码清单。"""
    from qrs.data.query.data_status import data_status

    settings = settings_at(tmp_path)
    other = get_feed(FEED, settings).model_copy(
        update={"feed_id": "fixture.us_equity.1d.raw"}
    )
    write_json(
        settings.config_root / f"data/feeds/{other.feed_id}.json",
        other.model_dump(mode="json"),
    )
    for symbol in ("X", "Y", "Z"):
        publish(settings, rows(symbol))
        result = merge_feed(
            settings,
            other.feed_id,
            rows(symbol),
            other.contract(),
            eligibility="research",
        )
    publish(settings, rows("A"))
    opened = []
    original = Path.open

    def observe(path, *args, **kwargs):
        """只记录读取，摘要核验和实际查询均保持完整。"""
        if path.name == "manifest.json" and other.feed_id in path.parts:
            opened.append(path.parent.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    value = data_status(settings, symbol="A")
    assert {a.feed_id for a in value.available} == {FEED, other.feed_id}
    assert [m.feed_id for m in value.symbol_matches] == [FEED]
    assert opened == [result["revision"]]


def test_projection_evidence_rechecks_identity_and_permission(tmp_path, monkeypatch):
    """热读复用原件，许可变化、摘要不符或原件替换必须重新判断。"""
    from qrs.data.assets.feed_evidence import (
        evidence_json,
        feed_header,
        read_projection,
        track_authorization,
    )
    from qrs.data.assets.paths import DatasetIntegrityError
    from qrs.io import sha256_file

    path = tmp_path / "manifest.json"
    grant = tmp_path / "grant"
    grant.write_text("read")
    fields = dict(
        feed_id="demo",
        revision="v1",
        audit_state="passed",
        start="2026-01-01",
        end_exclusive="2026-01-03",
        created_at="2026-01-04T00:00:00+00:00",
    )
    write_json(path, {**fields, "extra": "x" * 300_000})
    digest = sha256_file(path)
    reads, original = [], Path.read_bytes

    def counted(file):
        """只统计清单的真实读取。"""
        if file == path:
            reads.append(file)
        return original(file)

    @read_projection
    def project(*, revoke=False):
        """在权限确认后只返回投影。"""
        track_authorization(grant)
        revision = evidence_json(path, digest)["revision"]
        if revoke:
            grant.unlink()
        return revision

    monkeypatch.setattr(Path, "read_bytes", counted)
    assert project() == project() == "v1"
    assert feed_header(path, digest) == fields
    assert reads == [path]
    feed_header(path, digest)["revision"] = "ignored"
    evidence_json(path, digest)["revision"] = "ignored"
    assert project() == feed_header(path, digest)["revision"] == "v1"
    with pytest.raises(PermissionError, match="许可变化"):
        project(revoke=True)
    with pytest.raises(DatasetIntegrityError):
        feed_header(path, "0" * 64)
    replacement = path.with_suffix(".new")
    replacement.write_bytes(original(path).replace(b'"v1"', b'"v2"'))
    replacement.replace(path)
    with pytest.raises(DatasetIntegrityError):
        project()
    with pytest.raises(DatasetIntegrityError):
        feed_header(path, digest)


def test_display_reuses_only_verified_physical_rows(tmp_path, monkeypatch):
    """同一分块只解码一次，调用者改写、选键修订和原件损坏均不能穿透缓存。"""
    import pandas as pd

    from qrs.data.assets import feed_batches as batches
    from qrs.data.assets.paths import DatasetIntegrityError
    from qrs.io import sha256_file

    path = tmp_path / "bars.parquet"
    data = pd.DataFrame(
        dict(
            symbol=["A", "B"],
            timestamp=pd.to_datetime(["2026-01-01"] * 2, utc=True),
            close=[5.0, 6.0],
        )
    )
    data.to_parquet(path, index=False)
    keys = list(batches.key_tokens(data, ["symbol", "timestamp"]))
    entry = dict(file=path.name, sha256=sha256_file(path), selected_keys=keys)
    calls, read = [], batches.pq.read_table

    def counted(*args, **kwargs):
        """保留真实的投影与分区筛选。"""
        calls.append(kwargs["columns"])
        return read(*args, **kwargs)

    def display():
        """每次用相同物理窗口和当前逻辑版本。"""
        return batches.partition_frame(
            tmp_path,
            entry,
            symbols=["A"],
            columns=list(data.columns),
            cache_selection=True,
        )

    monkeypatch.setattr(batches.pq, "read_table", counted)
    display().loc[0, "close"] = 0
    assert list(display().close) == [5.0]
    entry["excluded_keys"] = keys[:1]
    assert display().empty
    assert calls == [list(data.columns)]
    path.write_bytes(b"modified")
    with pytest.raises(DatasetIntegrityError):
        display()


def test_china_margin_one_symbol_decodes_one_row(tmp_path, monkeypatch):
    """不同报告日与同日其他证券均不增加单证券单日报告的解码行数。"""
    import pandas as pd

    from qrs.data.assets import feed_read

    settings = settings_at(tmp_path)
    feed = get_feed("szse.cn_margin.1d.report", settings)
    for day in ("2026-12-21", "2026-12-22"):
        stamp = pd.Timestamp(day, tz="Asia/Shanghai")
        table = pd.DataFrame(
            dict(
                symbol=[f"{v:06}.SZSE" for v in range(100)],
                timestamp=stamp,
                available_at=stamp + pd.Timedelta(hours=17),
                financing_balance=range(100),
            )
        )
        result = merge_feed(settings, feed.feed_id, table, feed.contract())
    calls = []
    original = feed_read.read_partition

    def counted(*args, **kwargs):
        """记录真正返回的行数。"""
        data = original(*args, **kwargs)
        calls.append(len(data))
        return data

    monkeypatch.setattr(feed_read, "read_partition", counted)
    data = feed_read.read_feed_frame(
        ReadonlyDataIndex(settings),
        feed.feed_id,
        result["revision"],
        symbols=["000042.SZSE"],
        start="2026-12-22",
        end_exclusive="2026-12-23",
    )
    assert calls == [1] and data.financing_balance.tolist() == [42]


def test_overview_coverage_integrity_and_scope(tmp_path):
    """逐字段对照原件与摘要，部分授权、热撤权、摘要损坏和原件变化分别处理。"""
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    from qrs.data.assets.feed_index import index_feed_coverage
    from qrs.data.assets.index import DataIndex
    from qrs.data.assets.paths import DatasetIntegrityError
    from qrs.data.query.data_status import asset_health

    settings = settings_at(tmp_path)
    publish(settings, rows("A"))
    publish(settings, rows("B", day="2026-12-02"))
    registry = DataIndex(settings)
    baseline = asset_health(settings)
    assert baseline[0] == 1 and baseline[1]
    with sqlite3.connect(settings.registry_path) as db:
        db.execute("UPDATE feed_coverage SET header='broken'")
    assert asset_health(settings) == baseline
    with sqlite3.connect(settings.registry_path) as db:
        assert db.execute("SELECT DISTINCT header FROM feed_coverage").fetchall() == [
            ("broken",)
        ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(index_feed_coverage, [registry, registry]))
    assert result == [{"indexed_coverage_versions": 1}] * 2
    assert asset_health(settings) == baseline
    path = settings.config_root / "data/access.yaml"
    write_json(path, dict(feeds={FEED: dict(symbols=["A"])}))
    assert asset_health(settings) == baseline
    write_json(path, dict(feeds={FEED: dict(symbols=["Z"])}))
    assert asset_health(settings)[:2] == (0, None)
    write_json(path, dict(feeds={FEED: dict(read=False)}))
    assert asset_health(settings)[2][0]["code"] == "FEED_READ_RESTRICTED"
    path.unlink()
    row = DataFeedQuery(settings, registry).revisions()[0]
    manifest = Path(row["path"]) / "manifest.json"
    manifest.write_bytes(manifest.read_bytes() + b" ")
    with pytest.raises(DatasetIntegrityError):
        asset_health(settings)


def test_large_coverage_header(tmp_path):
    """合成 558 万个业务键，对照索引、原件头和普通可变副本。"""
    import json
    from time import perf_counter

    from qrs.data.assets.feed_evidence import (
        coverage_record,
        evidence_json,
        feed_header,
    )
    from qrs.io import sha256_file

    header = dict(
        feed_id=FEED,
        dataset_id=FEED,
        source_id="data_feed",
        revision="demo",
        audit_state="passed",
        start="2026-01-01",
        end_exclusive="2026-12-01",
        created_at="2026-12-01T00:00:00+00:00",
        eligibility="research",
        subject_count=558,
        row_count=5_580_000,
        symbols=[str(i) for i in range(558)],
        contract={"feed_id": FEED},
    )
    path = tmp_path / "manifest.json"
    with path.open("w") as stream:
        stream.write(json.dumps(header)[:-1] + ',"partitions":[')
        for i in range(558):
            if i:
                stream.write(",")
            json.dump(
                dict(selected_keys=[f"{i:03d}-{n:06d}" for n in range(10000)]), stream
            )
        stream.write("]}")
    digest = sha256_file(path)
    index = coverage_record(header, digest)[3]
    start = perf_counter()
    indexed = feed_header(path, digest, coverage=True, indexed=index)
    middle = perf_counter()
    assert feed_header(path, digest, coverage=True) == indexed
    original = perf_counter()
    copy = evidence_json(path, digest)
    assert coverage_record(copy, digest)[3] == index
    copy["partitions"][0]["selected_keys"][0] = "changed"
    assert (
        evidence_json(path, digest)["partitions"][0]["selected_keys"][0] == "000-000000"
    )
    print(
        "coverage seconds", middle - start, original - middle, perf_counter() - original
    )
