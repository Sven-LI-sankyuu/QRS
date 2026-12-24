"""用离线行情核对看盘分页、共享订阅、六类公式、来源协议与两种公网入口。"""

import asyncio
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from qrs.api.app import create_app
from qrs.api.queries.terminal_research import matches, published_factor
from qrs.api.terminal import Layer
from qrs.config import Settings
from qrs.data.query import terminal
from qrs.data.query.indicators import compute_layers
from qrs.data.sources import watch
from qrs.data.sources.crypto.binance.watch import stream_bar
from qrs.data.sources.watch_symbols import WatchBar, search, symbol
from qrs.io import sha256_file, write_json, write_yaml
from qrs.strategy.query.review_indicators import reference_values


@pytest.fixture
def workspace(tmp_path):
    """创建只含空目录的临时工作区。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    return settings


def test_published_cannot_read_hot_terminal(workspace, monkeypatch):
    """独立发布的读者不能读取本机热缓存、查询行情或建连。"""
    monkeypatch.setenv("QRS_PUBLIC_SCOPE", "published")
    calls = []

    def sample(_, item, interval, start, end):
        """记录真实调用次数。"""
        calls.append(item.key)
        return [], 0, False

    monkeypatch.setattr(watch, "history", sample)
    with TestClient(create_app(workspace)) as client:
        url = "/api/terminal/history?key=spot:BTCUSDT&interval=1d"
        assert client.get(url).status_code == 200
        assert client.app.state.terminal.cache
        client.headers["x-quant-reader"] = "public"
        for path in (
            url,
            "/api/terminal/symbols",
            "/api/terminal/quotes?keys=spot:BTCUSDT",
            "/api/terminal/research",
            "/api/terminal/stream?key=spot:BTCUSDT&interval=1m",
        ):
            response = client.get(path)
            assert response.status_code == 404 and "BTCUSDT" not in response.text
        assert client.post("/api/terminal/indicators", json={}).status_code == 403
        assert calls == ["spot:BTCUSDT"] and not client.app.state.terminal.streams
        assert not list(workspace.data_sources_root.iterdir())


def test_remote_workspace_terminal(workspace, monkeypatch):
    """已认证工作区可读行情和计算指标，推送不缓冲，业务写入仍拒绝。"""
    monkeypatch.setenv("QRS_PUBLIC_SCOPE", "workspace")

    async def sample(self, item, interval):
        """有限事件用于检查服务端推送的实际编码与响应头。"""
        yield 'data: {"state":"interrupted"}\n\n'

    monkeypatch.setattr(terminal.Terminal, "subscribe", sample)
    monkeypatch.setattr(watch, "history", lambda *_: ([], 0, False))
    with TestClient(create_app(workspace)) as client:
        url = "/api/terminal/history?key=spot:BTCUSDT&interval=1d"
        local = client.get(url).json()
        client.headers["x-quant-reader"] = "public"
        config = client.get("/api/runtime-config").json()
        assert config["allow_review"] and not config["allow_writes"]
        assert client.get(url).json() == local
        assert (
            client.get("/api/terminal/symbols?q=BTCUSDT").json()[0]["code"] == "BTCUSDT"
        )
        stream = client.get("/api/terminal/stream?key=spot:BTCUSDT&interval=1m")
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert stream.headers["cache-control"] == "private, no-store"
        assert stream.text == 'data: {"state":"interrupted"}\n\n'
        batch = {
            "rows": [[1, 10, 1, False], [2, 12, 1, False]],
            "layers": [{"kind": "MA", "period": 2}],
            "offset": 0,
        }
        result = client.post("/api/terminal/indicators", json=batch)
        assert result.json()[0]["lines"][0]["values"] == [None, 11]
        assert result.headers["cache-control"] == "private, no-store"
        for path in (
            "/api/terminal/history",
            "/api/preferences",
            "/api/terminal/indicators/",
        ):
            assert client.post(path, json=batch).status_code == 403
        assert client.put("/api/terminal/indicators", json=batch).status_code == 403
        assert client.get("/api/data-health").status_code == 404


def test_identity_and_sessions():
    """现货、永续、标记价、港股跨源、午休、周界及收益率单位。"""
    assert {x.key for x in search("BTCUSDT")} == {
        "spot:BTCUSDT",
        "perp:BTCUSDT",
        "mark:BTCUSDT",
    }
    assert {x.provider for x in search("腾讯")} == {"yahoo_finance", "eastmoney"}
    assert [s.key for s in search("Apple")] == ["yahoo:AAPL"]
    assert [s.key for s in search("000300")] == ["sh:000300"]
    assert watch.secid(symbol("hk:0700.HK")) == "116.00700"
    assert symbol("yahoo:^TNX").currency == "%"
    assert symbol("yahoo:GC=F").product == "continuous_future"
    assert "4h" not in symbol("sh:600519").intervals
    start = int(pd.Timestamp("2025-03-03", tz="Asia/Shanghai").timestamp())
    grid = watch.slots(symbol("sh:600519"), "5m", start, start + 86400)
    rows = [(a, b) for a, b in grid.values() if start <= a < start + 86400]
    assert len(rows) == 48 and rows[24][0] - rows[23][1] == 5400
    end = terminal.window(symbol("spot:BTCUSDT"), "1w", None, 0)[1]
    assert pd.Timestamp(end, unit="s").weekday() == 0
    data = {
        "feed_id": "binance.spot.1h.raw",
        "symbols": ["BTCUSDT"],
        "price_adjustment": "none",
    }
    assert matches(symbol("spot:BTCUSDT"), data, factor=True)
    assert not matches(symbol("perp:BTCUSDT"), data)


def test_formula_equivalence_and_revisions():
    """跨十页与复盘一次计算逐点相等。缺柱后重新预热，缺量仅禁用 VOL。"""
    rows = [(i, 100 + i % 31 + i % 7 / 10, i % 70, False) for i in range(6000)]
    layers = [
        Layer(kind=kind, period=p)
        for kind, p in zip(
            ["MA", "EMA", "BOLL", "RSI", "MACD", "VOL"],
            [20, 20, 20, 14, 9, 20],
            strict=True,
        )
    ]
    result = compute_layers(rows, layers, 0)
    frame = pd.DataFrame(rows, columns=["time", "close", "volume", "gap"])
    for item in result:
        expected = reference_values(frame, item["kind"], item["period"])
        for line in item["lines"]:
            assert line["values"] == [
                float(v) if pd.notna(v) else None for v in expected[line["key"]]
            ]
    rows[-1] = (5999, 199.0, None, False)
    tail = compute_layers(rows, layers, 5999)
    assert tail[-1]["state"] == "missing"
    assert (
        tail[1]["lines"][0]["values"]
        == compute_layers(rows, layers, 0)[1]["lines"][0]["values"][-1:]
    )
    rows[-2] = (5998, 120, 80, True)
    assert compute_layers(rows, layers, 5998)[0]["state"] == "warming"


def test_shared_subscription_and_pages(workspace, monkeypatch):
    """相同页与实时流分别合并，最后一个读者退出时关闭上游。"""
    calls = []

    def history(_, item, interval, start, end):
        """合成完整页。"""
        calls.append(("history", start, end))
        return [], 0, False

    async def events(*args):
        """暴露订阅关闭时刻。"""
        calls.append("start")
        try:
            yield WatchBar(
                time=0,
                end=60,
                open=10,
                high=12,
                low=9,
                close=11,
                volume=2,
                closed=False,
                event=1,
                received=2,
            )
            await asyncio.sleep(120)
        finally:
            calls.append("closed")

    async def verify():
        """等待两位订阅者收到同一条首推并检查取消。"""
        service = terminal.Terminal(workspace)
        item = symbol("spot:BTCUSDT")
        a, b = await asyncio.gather(
            *(service.page(item, "1m", None, 0) for _ in range(2))
        )
        assert a == b and len(calls) == 1 and a.end - a.since == 6000 * 60
        previous = await service.page(item, "1m", a.start, 0, since=a.since)
        assert previous.end == a.start and previous.since == a.since
        readers = [service.subscribe(item, "1m") for _ in range(2)]
        left, right = await asyncio.gather(*(anext(r) for r in readers))
        assert left == right and '"state":"sync"' in left and calls.count("start") == 1
        await readers[0].aclose()
        assert service.streams
        await readers[1].aclose()
        await asyncio.sleep(0)
        assert not service.streams and calls[-1] == "closed"

    monkeypatch.setattr(watch, "history", history)
    monkeypatch.setattr(terminal, "events", events)
    asyncio.run(verify())


def test_stream_identity():
    """拒绝不匹配的产品及混淆周期。"""
    message = {
        "e": "kline",
        "s": "BTCUSDT",
        "E": 61000,
        "k": dict(
            t=0,
            T=59999,
            s="BTCUSDT",
            i="1m",
            o="12",
            c="13",
            h="14",
            l="11",
            v="2",
            x=True,
        ),
    }
    bar = stream_bar(message, symbol("spot:BTCUSDT"), "1m")
    assert bar.closed and bar.volume == 2 and bar.event == 61000 and bar.end == 60
    for key, interval in [
        ("mark:BTCUSDT", "1m"),
        ("spot:ETHUSDT", "1m"),
        ("spot:BTCUSDT", "1h"),
    ]:
        with pytest.raises(ValueError):
            stream_bar(message, symbol(key), interval)


def test_published_factor_delay_and_identity(workspace):
    """真实 Parquet 与摘要校验，延迟可知的值不能提前输出，版本冲突被拒。"""
    directory = (
        workspace.data_sources_root / "factor_values/datasets/example/revisions/r1"
    )
    directory.mkdir(parents=True)
    run = workspace.experiments_root / "sample/runs/run"
    run.mkdir(parents=True)
    data = dict(
        source_id="yahoo_finance",
        dataset_id="daily",
        revision="v1",
        frequency="1d",
        symbols=["AAPL"],
        price_adjustment="split",
        start="2024-01-01",
        end_exclusive="2025-01-01",
    )
    parent = workspace.data_sources_root / "yahoo_finance/datasets/daily/revisions/v1"
    parent.mkdir(parents=True)
    raw = parent / "AAPL.csv"
    pd.DataFrame(
        [
            dict(
                symbol="AAPL",
                date="2024-03-04",
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=1000,
            )
        ]
    ).to_csv(raw, index=False)
    write_json(
        parent / "manifest.json",
        dict(
            source_id="yahoo_finance",
            dataset_id="daily",
            revision="v1",
            symbols=["AAPL"],
            files=[dict(file="AAPL.csv", sha256=sha256_file(raw))],
        ),
    )
    write_json(
        parent / "quality_report.json",
        dict(manifest_sha256=sha256_file(parent / "manifest.json")),
    )
    formula = dict(
        definition=dict(factor_id="price_momentum"), parameters={"period": 5}
    )
    write_yaml(
        run / "run.yaml",
        dict(
            run_id="run",
            status="completed",
            resolved_config=dict(code_revision="c1", data=data),
        ),
    )
    write_json(run / "factor_metrics.json", dict(definitions={"m": formula}))
    write_json(
        run / "manifest.json",
        dict(
            run_id="run",
            files=[
                dict(path=p.name, bytes=p.stat().st_size, sha256=sha256_file(p))
                for p in run.iterdir()
            ],
        ),
    )
    at = pd.Timestamp("2024-03-04 21:00:00", tz="UTC")
    values = directory / "values.parquet"
    pd.DataFrame(
        [
            dict(
                stage="raw",
                factor_id="price_momentum",
                instrument_id="AAPL",
                output_key="m",
                observed_at=at,
                available_at=at + pd.Timedelta(hours=1),
                value=12.5,
            )
        ]
    ).to_parquet(values)
    manifest = dict(
        schema_version="2.0",
        source_id="factor_values",
        dataset_id="example",
        revision="r1",
        source_run_id="run",
        code_revision="c1",
        output_key="m",
        data=data,
        stage="raw",
        formula=formula,
        factor_source_sha256=None,
        files=[dict(sha256=sha256_file(values), bytes=values.stat().st_size)],
    )
    write_json(directory / "manifest.json", manifest)
    write_json(
        directory / "quality_report.json",
        dict(
            status="passed",
            manifest_sha256=sha256_file(directory / "manifest.json"),
            values_sha256=sha256_file(values),
        ),
    )
    query = SimpleNamespace(
        settings=workspace, registry=SimpleNamespace(get_run_path=lambda _: run)
    )
    row = dict(path=directory, dataset_id="example", revision="r1")
    args = (query, symbol("yahoo:AAPL"), "1d", row, int(at.timestamp()) - 100)
    assert published_factor(*args, int(at.timestamp())) is None
    layer = published_factor(*args, int(at.timestamp()) + 7200)
    assert layer.values == [(int(at.timestamp()) + 3600, 12.5)]
    manifest["code_revision"] = "c2"
    write_json(directory / "manifest.json", manifest)
    with pytest.raises(ValueError):
        published_factor(*args, int(at.timestamp()) + 7200)


def test_watch_provider_rows(workspace, monkeypatch):
    """核对两种分钟时间口径、跨页缺柱、缺量与不对齐的快照。"""
    from contextlib import nullcontext

    payload = {}

    class Response:
        """模拟供应商的 HTTP 响应。"""

        def raise_for_status(self):
            """本样本为成功响应。"""

        def json(self):
            """返回当前测试页。"""
            return payload

    session = SimpleNamespace(get=lambda *args, **kwargs: Response())
    monkeypatch.setattr(watch, "build_http_session", lambda *args: nullcontext(session))
    start = int(pd.Timestamp("2025-03-03 09:30", tz="Asia/Shanghai").timestamp())
    payload.update(
        rc=0,
        data=dict(code="600519", market=1, klines=["2025-03-03 09:35,11,12,13,10,75"]),
    )
    rows, missing, trailing = watch.history(
        workspace, symbol("sh:600519"), "5m", start, start + 600
    )
    assert (rows[0].time, rows[0].close, rows[0].high, rows[0].volume) == (
        start,
        12,
        13,
        75,
    )
    assert (missing, trailing) == (1, True)
    start = int(pd.Timestamp("2025-03-03 09:30", tz="America/New_York").timestamp())
    meta = dict(
        symbol="AAPL",
        instrumentType="EQUITY",
        currency="USD",
        dataGranularity="1m",
        regularMarketTime=start + 129,
    )
    result = dict(
        meta=meta,
        timestamp=[start, start + 120, start + 129],
        indicators={
            "quote": [dict(open=[10] * 3, close=[11] * 3, high=[12] * 3, low=[8] * 3)]
        },
    )
    payload.update(chart=dict(error=None, result=[result]))
    rows, missing, trailing = watch.history(
        workspace, symbol("yahoo:AAPL"), "1m", start, start + 180
    )
    assert (
        len(rows),
        rows[1].time,
        rows[1].volume,
        rows[1].gap,
        missing,
        trailing,
    ) == (2, start + 120, None, True, 1, False)
    result["timestamp"][1] += 1
    with pytest.raises(ValueError):
        watch.history(workspace, symbol("yahoo:AAPL"), "1m", start, start + 180)


def test_overview_pulse_is_local_cache_only(workspace, monkeypatch):
    """概览与快照不发起行情查询，临时标的按完整身份解析，远端没有自选。"""
    from qrs.data.sources.watch_symbols import WatchQuote

    monkeypatch.setenv("QRS_PUBLIC_SCOPE", "workspace")
    monkeypatch.setattr(watch, "quotes", lambda *_: pytest.fail("unexpected quote"))
    with TestClient(create_app(workspace)) as client:
        pulse = "/api/market-watch/pulse"
        initial = client.get(pulse).json()
        assert len(initial["keys"]) == 6 and initial["quotes"] == []
        key = initial["keys"][1]
        url = "/api/terminal/symbol?key="
        assert client.get(url + key).json()["key"] == key
        assert client.get(url + "UNKNOWN").status_code == 422
        row = WatchQuote(
            key=key,
            price=42,
            previous=41,
            basis="24h",
            at=10,
            low=None,
            high=None,
            status="open",
        )
        client.app.state.terminal.cache["spot", "quotes", (key,)] = (0, [row])
        assert client.get(pulse).json()["quotes"] == [row.model_dump()]
        summary = client.get("/api/overview").json()
        assert summary["counts"]["research_feeds"] == 0
        assert summary["counts"]["active_paper"] == 0
        client.headers["x-quant-reader"] = "public"
        assert client.get(pulse).status_code == 403
        remote = client.get("/api/overview").json()
        assert (
            remote["deployments"]
            == remote["alerts"]
            == remote["infrastructure"]["markets"]
            == []
        )
        assert all(
            remote["counts"][k] is None
            for k in ("research_feeds", "active_paper", "datasets", "latest_feed_at")
        )


def test_terminal_failure_boundary(workspace, monkeypatch, caplog):
    """限流、身份、网络、参数和代码缺陷分别返回受控原因，禁止响应和日志泄漏。"""
    import requests

    from qrs.data.sources.watch_symbols import QuoteProtocolError

    def fail(*args):
        """构造同一查询入口下的各种失败。"""
        raise _error

    monkeypatch.setenv("QRS_PUBLIC_SCOPE", "workspace")
    monkeypatch.setattr(watch, "quotes", fail)
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = "83"
    with TestClient(create_app(workspace)) as client:
        for _error, status, detail in [
            (requests.Timeout(), 504, "timeout"),
            (requests.ConnectionError(), 502, "upstream_transport"),
            (requests.HTTPError(response=response), 429, "upstream_rate"),
            (QuoteProtocolError(), 502, "upstream_protocol"),
            (TypeError("private-sample"), 500, "internal"),
        ]:
            result = client.get("/api/terminal/quotes?keys=spot:BTCUSDT")
            assert result.status_code == status and result.json()["detail"] == detail
            public = client.get(
                "/api/terminal/quotes?keys=spot:BTCUSDT",
                headers={"x-quant-reader": "public"},
            )
            assert public.status_code == status and public.json() == {"detail": detail}
            if status == 429:
                assert public.headers["Retry-After"] == "83"
                assert result.headers["Retry-After"] == "83"
        assert "private-sample" not in caplog.text and "test_terminal.py" in caplog.text
        result = client.get(
            "/api/terminal/history?key=spot:BTCUSDT&interval=1d&until=1"
        )
        assert result.status_code == 422


def test_cancelled_reader_keeps_slot_until_completion(tmp_path):
    """两个读者依次退出时，阻塞的实际发送仍占用该来源名额。"""
    from threading import Event

    started, finish = Event(), Event()
    sends = []

    def slow(settings):
        """模拟不可中断的供应商传输。"""
        sends.append(1)
        started.set()
        assert finish.wait(5)
        return []

    async def scenario():
        """取消共享读取后其他来源首批仍可返回。"""
        service = terminal.Terminal(None)
        key = ("slow", "quotes", ("A",))
        tasks = [asyncio.create_task(service._call(key, 1, slow)) for _ in range(2)]
        try:
            assert await asyncio.to_thread(started.wait, 2)
            for task in tasks:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert key in service.pending and len(sends) == 1
            assert await service._call(("fast", "first"), 1, lambda _: 42) == 42
        finally:
            finish.set()
        assert await service._call(key, 1, slow) == []
        assert not service.pending and len(sends) == 1

    asyncio.run(scenario())


def test_fixed_window_suffix_and_omitted_history():
    """预热段与完整历史对齐。全局缺量优先于缺口上限，尾部新缺口重置预热。"""
    rows = [(i, 100 + i % 29, i % 31, i == 102) for i in range(128)]
    layers = [Layer(kind=k, period=20) for k in ("MA", "VOL", "BOLL")]
    for first in (101, 109, 127):
        full = compute_layers(rows, layers, 0)
        tail = compute_layers(rows[first - 19 :], layers, 19)
        for expected, actual in zip(full, tail, strict=True):
            assert expected["state"] == actual["state"]
            for left, right in zip(expected["lines"], actual["lines"], strict=True):
                assert left["key"] == right["key"]
                assert left["values"][first:] == pytest.approx(
                    right["values"], abs=1e-8
                )
    result = compute_layers(
        rows[-20:], layers, 19, prefix_gaps=256, prefix_missing_volume=True
    )
    assert [r["state"] for r in result] == ["gaps", "missing", "gaps"]
