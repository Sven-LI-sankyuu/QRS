"""用公开时间、价格和隔离身份验收固定输入、发布切换与只读投影。"""

from copy import deepcopy
from types import SimpleNamespace as Object

import pytest

from qrs.api.public_view import mask_workspace
from qrs.deployment.observation.review_source import _review_evidence
from qrs.deployment.releases.replay import _digest, check_input, check_journal
from qrs.strategy.indicator_overlays import decision_overlays
from qrs.strategy.query.review_indicators import frozen_lines
from qrs.strategy.query.review_models import ReviewCapabilities


def compiled_source(query, identity, revision):
    """按固定观察提供的原件测试发布阶段核验。"""
    import pandas as pd

    published = query.published(identity, revision)
    instance = query.registry.bounded(identity)
    cutoff = pd.Timestamp(published["generated_at"])
    caps = ReviewCapabilities(
        source_id=identity,
        revision=str(revision),
        available=False,
        currency=instance.currency,
        scope=published.get("activity_scope", "unknown"),
        symbols=published["review_symbols"],
        through=cutoff.isoformat(),
    )
    events_key, events = query._select_history(identity, "events", published)
    snapshots = query._select_history(identity, "snapshots", published)[1]
    caps, source = _review_evidence(
        query, instance, caps, cutoff, set(caps.symbols), snapshots, events, events_key
    )
    return caps, source, published


def test_replay_prefix_conflicts_and_tail():
    """同一份原件不能被同身份改价、删标的、改可知时刻或改变顺序。"""
    bar = dict(open=101, high=102, low=99, close=100, volume=300)
    proof, events = [], []
    for day in ("10", "11"):
        at = f"2024-01-{day}T21:00:00Z"
        decision = dict(
            available_at=at,
            signal_at=at.replace("00Z", "01Z"),
            input_version="daily@0123456789abcdef",
            features=dict(bars={"A": bar, "B": bar}),
        )
        proof.append(dict(available_at=at, sha256=_digest(decision)))
        events.extend(
            [
                Object(
                    kind="deployment_input",
                    event_id="input:" + day,
                    payload=dict(event_id=day, decision=decision),
                ),
                Object(
                    kind="deployment_complete",
                    event_id="complete:" + day,
                    payload=dict(event_id=day),
                ),
            ]
        )
    assert check_journal(proof, events[:2], complete=False) == 1
    assert check_journal(proof, events, complete=True) == 2
    for bad in [events[:2], events[::-1], events[2:], events[:1], events + events]:
        with pytest.raises(ValueError):
            check_journal(proof, bad, complete=True)
    for mutation in ("price", "missing", "future", "extra"):
        row = deepcopy(events[0].payload)
        features = row["decision"]["features"]
        if mutation == "price":
            features["bars"]["A"]["close"] += 0.01
        elif mutation == "missing":
            del features["bars"]["A"]
        elif mutation == "future":
            row["decision"]["available_at"] = events[2].payload["decision"][
                "available_at"
            ]
        else:
            features["score"] = 1
        with pytest.raises(ValueError):
            check_input(proof, 0, row)


def test_review_turnover_and_conflict(monkeypatch):
    """冲突只影响对应柱，观察代、发布、参数与每次实际读数分别保存。"""
    a, b = "demo@0123456789abcdef", "demo@1123456789abcdef"
    instance = Object(
        strategy_id="demo",
        end_exclusive=None,
        currency="USD",
        timezone="America/New_York",
        calendar="XNYS",
        started_at="2024-01-01T00:00:00Z",
    )
    contract = Object(
        data_kind="equity_bars",
        calendar="XNYS",
        timezone=instance.timezone,
        frequency="1d",
        price_adjustment="raw",
        currency="USD",
    )
    monkeypatch.setattr(
        "qrs.deployment.observation.review_source.frozen_feed_contract",
        lambda *args, **kwargs: (contract, {}),
    )
    records = []
    for day, version, period, symbol in [
        (9, a, 5, "A"),
        (10, a, 5, "A"),
        (10, b, 20, "A"),
        (11, b, 20, "A"),
        (12, b, 20, "B"),
    ]:
        date = f"2024-01-{day:02}"
        close = date + "T21:00:00Z"
        records.append(
            dict(
                deployment_id="demo",
                release_id=f"r{period}",
                input_version=version,
                instrument_id=symbol,
                decision_id=str(day),
                decision_at=close,
                session_date=date,
                available_at=close,
                bar_open_at=date + "T14:30:00Z",
                bar_close_at=close,
                context_metrics=dict(value=day),
                indicators=[
                    dict(
                        key="fast",
                        name="均线",
                        metric="value",
                        parameters=dict(window=period),
                    )
                ],
            )
        )

    def published(identity, revision):
        """固定版本只返回当时的历史。"""
        return dict(
            revision=revision,
            activity_scope="single",
            review_symbols=["A"],
            generated_at=f"2024-01-{revision:02}T22:00:00Z",
        )

    query = Object(
        settings=None,
        published=published,
        registry=Object(bounded=lambda _: instance),
        _select_history=lambda _, kind, p: (
            (),
            []
            if kind == "snapshots"
            else [
                dict(kind="decision_record", payload=r, recorded_at=r["decision_at"])
                for r in records
            ],
        ),
    )
    caps, source, _ = compiled_source(query, "demo", 12)
    assert caps.symbols == ["A", "B"] and caps.input_versions == [a, b] and caps.reason
    assert len(source["evidence"]) == 3
    old, _, _ = compiled_source(query, "demo", 9)
    assert old.symbols == ["A"] and old.input_versions == [a]
    points = [
        p
        for ref in (a, b)
        for p in decision_overlays(records, "demo", "1d", "raw", ref, "12")
    ]
    source["instrument_id"] = "A"
    lines = frozen_lines(points + points, source, "1d", caps.start, caps.end)
    assert len({line["key"] for line in lines}) == 2
    assert [line["points"][0]["value"] for line in lines] == [9, 11]
    with pytest.raises(ValueError, match="冲突"):
        frozen_lines(
            points + [dict(points[0], value=1)], source, "1d", caps.start, caps.end
        )


def test_login_projection():
    """保留账户事实和登录路由，嵌套账号、凭据及说明文字中的复述均不输出。"""
    paper_account = "DU" + "0" * 7
    raw = dict(
        login_path="/login",
        account=dict(
            account_id="12345678", equity=1234.56, positions=[dict(quantity=15)]
        ),
        auth=dict(api_key="ABCdef123", password="private"),
        notes=f"12345678 ABCdef123 {paper_account}",
    )
    out = mask_workspace(raw)
    assert all(
        k not in str(out) for k in ("12345678", "ABCdef123", "private", paper_account)
    )
    assert (
        out["account"]["equity"] == 1234.56
        and out["account"]["positions"][0]["quantity"] == 15
    )
    assert out["login_path"] == "/login"


def test_account_activity_directions():
    """按账户全范围合并真实成交，策略计数保持隔离。"""
    from qrs.strategy.query.activity import activity_response

    def event(key, kind="fill", side=None, scope="strategy"):
        """构造同一交易日的不同来源事件。"""
        return dict(
            event_id=key,
            kind=kind,
            side=side,
            scope=scope,
            session_date="2024-01-10",
            at="2024-01-10T17:00:00Z",
        )

    buy = event("b", side="buy")
    sell = event("s", side="sell", scope="account")
    order = event("o", kind="order", side="sell")
    for rows, marker in (
        ([buy, buy, order], "buy"),
        ([sell], "sell"),
        ([buy, sell], "both"),
        ([event("d", kind="decision")], None),
        ([order], None),
        ([event("u"), buy], "buy"),
        ([event("u")], None),
        ([event("c", kind="closed_trade")], None),
    ):
        data = activity_response(
            "sample",
            "frozen",
            "portfolio",
            {},
            rows,
            observations=[dict(date=buy["at"], value=100)],
        )
        day = data.days[0]
        assert day.account_marker == data.points[0].account_marker == marker
        assert day.buy_count == int(buy in rows)
        assert day.sell_count == 0
        assert day.account_fill_count == int(sell in rows)


def test_exact_review_base_and_gaps():
    """最晚首值遇到其他证券缺价时，须求完整交集。"""
    from qrs.strategy.query.market_review import comparison_capabilities, review_prices
    from qrs.strategy.query.review_models import ReviewCapabilities

    samples = {"A": [1, None, 3], "B": [None, 2, 4], "C": [None, 5, None]}

    def read(symbol, start, end):
        """读取三天的公开日终样本。"""
        prices = [
            dict(date=f"2024-01-{i}", at=f"2024-01-{i}T21:00:00Z", close=v)
            for i, v in enumerate(samples[symbol], 10)
        ]
        return dict(symbol=symbol, currency="USD", prices=prices)

    caps = ReviewCapabilities(
        source_id="s",
        revision="r",
        available=True,
        symbols=list(samples),
        native_interval="1d",
        intervals=["1d"],
    )
    source = dict(symbols=list(samples), read_closes=read, price_adjustment="none")
    info = comparison_capabilities(None, caps, source, '["A","B"]', "1d", None, None)
    assert info.first_observations == {"A": "2024-01-10", "B": "2024-01-11"}
    assert info.common_observation == "2024-01-12"
    assert len(info.comparison_timeline) == 3
    for symbol, expected in (("A", 3), ("B", 4), ("C", None)):
        path = review_prices(None, source, symbol, "1d", base=info.common_observation)
        assert path["base_close"] == expected
    disjoint = comparison_capabilities(
        None, caps, source, '["A","C"]', "1d", None, None
    )
    assert disjoint.common_observation is None
    with pytest.raises(ValueError, match="冻结范围"):
        comparison_capabilities(None, caps, source, '["Z"]', "1d", None, None)


def test_review_partition_validation(tmp_path, monkeypatch):
    """并发校验只计算一次。原址等长替换、清单摘要变化、读取中改写均拒绝。"""
    import hashlib
    import os
    from concurrent.futures import ThreadPoolExecutor

    from qrs.data.assets.paths import open_verified_dataset_file

    path = tmp_path / "prices"
    path.write_bytes(b"sample")
    stat = path.stat()
    digest = hashlib.sha256(b"sample").hexdigest()
    calls = []
    original = hashlib.file_digest

    def count(handle, algorithm):
        """记录实际摘要计算。"""
        calls.append(handle.name)
        return original(handle, algorithm)

    def read(expected=digest):
        """每个读者有独立的文件句柄。"""
        with open_verified_dataset_file(
            tmp_path, path.name, expected, reuse_digest=True
        ) as file:
            return file.read()

    monkeypatch.setattr(hashlib, "file_digest", count)
    with ThreadPoolExecutor(5) as pool:
        assert list(pool.map(read, [digest] * 5)) == [b"sample"] * 5
    assert len(calls) == 1
    with pytest.raises(ValueError, match="不匹配"):
        read("0" * 64)
    with pytest.raises(ValueError, match="变化"):
        with open_verified_dataset_file(tmp_path, path.name, digest, reuse_digest=True):
            other = tmp_path / "new"
            other.write_bytes(b"edited")
            os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            other.replace(path)
    with pytest.raises(ValueError, match="不匹配"):
        read()


def test_minute_session_buckets_and_limits(monkeypatch):
    """缺一分钟的桶不得参与归零，跨午休的日柱和会话截尾都遵守原聚合规则。"""
    import json

    import numpy as np
    import pandas as pd

    from qrs.data.query import candles
    from qrs.strategy.query.market_review import comparison_capabilities
    from qrs.strategy.query.review_models import ReviewCapabilities

    contract = Object(
        frequency="1m",
        time_basis="bar_start",
        timezone="Asia/Hong_Kong",
        calendar="XHKG",
        data_kind="cross_frequency_bars",
    )
    times = pd.date_range("2024-01-10T01:30Z", periods=150, freq="min").append(
        pd.date_range("2024-01-10T05:00Z", periods=180, freq="min")
    )
    sample = pd.DataFrame(
        dict(timestamp=times, open=4, high=5, low=2, close=3, volume=10)
    )
    for interval in ("1m", "5m", "1h", "4h", "1d"):
        for data in (sample, sample.drop(1)):
            assert candles._minute_candles(
                data, contract, interval
            ) == candles.aggregate_candles(data, contract, interval)

    def observed(*args):
        """使用准确的网格计数，包含缺口。"""
        for symbol, count in zip("ABCDE", [20000, 20000, 20000, 1, 20001], strict=True):
            yield symbol, np.array([1704880800]), count, None

    monkeypatch.setattr(candles, "minute_observations", observed)
    caps = ReviewCapabilities(
        source_id="s",
        revision="r",
        available=True,
        symbols=list("ABCDE"),
        intervals=["1m"],
        native_interval="1m",
    )
    info = comparison_capabilities(
        None, caps, {"minute_scope": {}}, json.dumps(caps.symbols), "1m", None, None
    )
    assert list(info.comparison_errors) == ["D", "E"]
    assert "六万" in info.comparison_errors["D"]
    assert "两万" in info.comparison_errors["E"]


def test_score_identity_survives_factor_names_and_translation():
    """因子名字可以含分隔符、排名前缀或与标准指标同名。"""
    from qrs.strategy.query.activity import recorded_metrics

    columns = {}
    scores = recorded_metrics(
        {
            "scores_json": '{"A":4}',
            "raw_components_json": '{"排名 · x":{"A":3},"score":{"A":2}}',
            "rank_components_json": '{"x":{"A":1}}',
            "target_json": '{"weights":{"A":-0.125, "B":0.25}}',
        },
        "A",
        columns,
    )
    assert {
        (col["kind"], col["factor"]): scores[key] for key, col in columns.items()
    } == {
        ("score", None): 4,
        ("raw", "排名 · x"): 3,
        ("raw", "score"): 2,
        ("rank", "x"): 1,
        ("target", None): -0.125,
        ("gross_target", None): 0.375,
    }


def test_minute_price_batch(tmp_path, monkeypatch):
    """跨行组读取一次，逐只复核起点和缺口。坏标的隔离，共享原件损坏整批失败。"""
    import pandas as pd

    from qrs.data.query import candles
    from qrs.io import sha256_file
    from qrs.strategy.query.market_review import review_price_batch, review_prices

    times = pd.date_range("2024-01-10T14:30Z", periods=12, freq="min")
    table = pd.DataFrame(
        dict(
            source_symbol="A",
            bar_start=times,
            session_open=times[0],
            session_close=times[0] + pd.Timedelta(hours=6.5),
            open=3,
            high=5,
            low=2,
            close=4,
            volume=10,
        )
    )
    file = tmp_path / "one_minute_bars.parquet"
    pd.concat([table, table.assign(source_symbol="B", close=3).drop(8)]).to_parquet(
        file, index=False, row_group_size=5
    )
    source = dict(
        symbols=["A", "B"],
        source_id="fixture",
        revision="v1",
        minute_scope=dict(
            root=tmp_path,
            sha256=sha256_file(file),
            starts={"A": times[0], "B": times[3]},
        ),
        start=times[0],
        end=times[-1] + pd.Timedelta(minutes=1),
        timezone="America/New_York",
        calendar="XNYS",
        price_currency="USD",
        price_adjustment="none",
    )
    expected = {s: review_prices(None, source, s, "1m") for s in source["symbols"]}
    assert expected["A"]["prices"][0]["close"] == 4
    assert expected["B"]["prices"][0]["at"] > expected["A"]["prices"][0]["at"]
    read = candles.pq.read_table
    calls = []

    def count(*args, **kwargs):
        """统计实际解码的原生分区。"""
        calls.append(kwargs["filters"])
        return read(*args, **kwargs)

    monkeypatch.setattr(candles.pq, "read_table", count)
    batch = review_price_batch(None, source, ["A", "missing", "B"], "1m")
    assert batch["paths"] == expected and list(batch["errors"]) == ["missing"]
    assert len(calls) == 1
    for invalid in ([], ["A", "A"], list("ABCDE")):
        with pytest.raises(ValueError, match="每批"):
            review_price_batch(None, source, invalid, "1m")
    file.write_bytes(b"broken")
    with pytest.raises(ValueError, match="SHA-256"):
        review_price_batch(None, source, ["A", "B"], "1m")


def test_journal_review_revalidates_prices_and_partitions(monkeypatch):
    """发布前核对逐柱原件，内容变化反映为新证据，局部选择不污染下一次核验。"""
    from qrs.deployment.query.trading_history import TradingHistory
    from qrs.strategy.query.market_review import review_prices

    minute = dict(
        instrument_id="DEMO.SMART",
        provider="ibkr",
        feed="realtime",
        coverage="full",
        started_at="2024-01-10T14:30:00Z",
        ended_at="2024-01-10T14:31:00Z",
        received_at="2024-01-10T14:31:01Z",
        open=100,
        high=105,
        low=99,
        close=101,
        volume=100,
        turnover=10000,
    )
    event = dict(
        row_key="bar",
        kind="consumed_bars",
        recorded_at="2024-01-10T14:31:03Z",
        journal_id="journal",
        source_digest="a" * 64,
        payload=dict(
            input_version="b" * 64, available_at="2024-01-10T14:31:02Z", bars=[minute]
        ),
    )
    version = 1
    instance = Object(
        strategy_id="sample",
        end_exclusive=None,
        currency="USD",
        calendar="XNYS",
        timezone="America/New_York",
        started_at="2024-01-10T14:00:00Z",
    )
    query = Object(
        registry=Object(bounded=lambda _: instance),
        settings=None,
        _history=TradingHistory(),
        published=lambda *_: dict(
            revision=1,
            generated_at="2024-01-10T14:35:00Z",
            activity_scope="single",
            review_symbols=["DEMO"],
        ),
        _select_history=lambda _, kind, view: (
            (version,),
            [event] if kind == "events" else [],
        ),
    )
    calls = []

    def page(settings, source, **filters):
        """从已核对的逐柱证据取价，记录原生页读取次数。"""
        close = next(iter(source["actual_bars"].values()))[3]
        calls.append(close)
        return dict(
            bars=[
                dict(
                    close=close,
                    close_at=minute["ended_at"],
                    available_at=minute["received_at"],
                    input_version=event["payload"]["input_version"],
                )
            ],
            gaps=[],
            has_more_after=False,
        )

    for expected in (101, 101, 102):
        if expected == 102:
            version += 1
            minute["close"] = expected
        caps, source, _ = compiled_source(query, "demo", 1)
        assert caps.symbols == ["DEMO"] and source["instrument_id"] == "DEMO"
        source["read_price_page"] = lambda *args, source=source: page(None, source)
        prices = review_prices(None, source, "DEMO", "1m")
        assert prices["prices"][0]["close"] == expected
        caps.symbols.clear()
        source["instrument_id"] = "other"
    assert calls == [101, 101, 102]


def test_position_bands_preserve_small_active_holdings(monkeypatch):
    """汇总色带保留真实的稀疏持仓，定位单一证券后不重复计入汇总。"""
    from qrs.strategy.query import review_positions as positions

    weights = [dict(symbol=f"s{i}", weight=0.02) for i in range(15)]
    weights += [dict(symbol="a", weight=0.01), dict(symbol="b", weight=-0.01)]
    row = dict(
        date="2024-01-10", at="2024-01-10T17:00:00Z", complete=True, weights=weights
    )
    data = positions.project_positions([row], mode="summary")
    visible = data["rows"][0]
    assert visible["count"] == 17
    assert visible["long"] == pytest.approx(0.31)
    assert visible["short"] == pytest.approx(-0.01)
    long, short = visible["weights"][-2:]
    assert long["group_side"] == "long" and long["members"] == [weights[-2]]
    assert short["group_side"] == "short" and short["members"] == [weights[-1]]
    focused = positions.project_positions([row], mode="summary", focus="a")
    bands = focused["rows"][0]["weights"]
    assert bands[-2] == weights[-2] and bands[-1] == short
    monkeypatch.setattr(positions, "MAX_CELLS", 16)
    bounded = positions.project_positions([row])
    assert all("members" not in band for band in bounded["rows"][0]["weights"])
    assert len(positions.project_positions([row], at=row["at"])["detail"]) == 17


def test_sparse_review_checks_flat_symbols_before_projection(tmp_path, monkeypatch):
    """省略大组合的空仓显示对象前仍逐日验明成员、路由身份与账户总额。"""
    import pandas as pd

    from qrs.experiment.query import market_review as review
    from qrs.strategy.query import review_positions as positions

    caps = Object(
        calendar="24/7", timezone="UTC", symbols=["a", "b"], price_currency=None
    )
    equity = [dict(date="2024-01-10", balance=100, market_value=20)]
    query = Object(_backtest_facts=lambda _: {"equity": equity})
    path = tmp_path / "positions.parquet"
    monkeypatch.setattr(positions, "MAX_CELLS", 1)
    monkeypatch.setattr(review, "run_review_source", lambda *a, **kw: (caps, None))
    monkeypatch.setattr(
        review, "verified_run_file", lambda q, r, f: path if f == path.name else None
    )

    def load(symbols, values):
        """构造可独立控制覆盖和金额的原始快照。"""
        pd.DataFrame(
            dict(
                date="2024-01-10",
                vt_symbol=symbols,
                position=values,
                market_value=values,
            )
        ).to_parquet(path)
        return review.run_review_positions(query, "run")["rows"][0]

    row = load(["a.SMART", "b"], [20, 0])
    assert row["complete"] and row["count"] == 1
    assert row["weights"] == [
        dict(symbol="a", weight=0.2, quantity=20, market_value=20)
    ]
    assert not load(["a"], [20])["complete"]
    assert not load(["a", "x"], [20, 0])["complete"]
    assert not load(["a", "b"], [19, 0])["complete"]
    with pytest.raises(ValueError, match="身份重复"):
        load(["a.SMART", "a"], [20, 0])


@pytest.mark.parametrize("days,count", [(1, 500), (2000, 50)])
def test_full_and_grouped_at_display_budget(days, count):
    """高持仓和长历史分别在真实预算上限对照逐项、汇总和超限后的明细。"""
    from datetime import date, timedelta

    from qrs.strategy.query.review_positions import project_positions

    weights = [dict(symbol=str(i), weight=0.8 / count) for i in range(count)]
    rows = []
    for index in range(days + 1):
        day = (date(2010, 1, 1) + timedelta(days=index)).isoformat()
        rows.append(
            dict(date=day, at=day + "T16:00:00Z", complete=True, weights=weights)
        )
    full = project_positions(rows[:-1], mode="full")
    grouped = project_positions(rows[:-1], mode="summary")
    assert not full["grouped"] and grouped["grouped"]
    for whole, summary in zip(full["rows"], grouped["rows"], strict=True):
        assert whole["weights"] == weights
        assert whole["count"] == summary["count"] == count
        assert sum(w["weight"] for w in summary["weights"]) == pytest.approx(0.8)
        assert len(summary["weights"][-1]["members"]) == count - 15
    if days == 1:
        rows[-1] = dict(rows[-1], weights=[*weights, dict(symbol="extra", weight=0.1)])
    with pytest.raises(ValueError, match="超过绘制预算"):
        project_positions(rows, mode="full")
    assert project_positions(rows)["blocked"]
    assert len(project_positions(rows, at=rows[0]["at"])["detail"]) == count


def test_batch_fill_snapshot(monkeypatch):
    """跨页、跨窗口、带路由的成交只解码一次，下一请求重新核验冲突。"""
    from qrs.experiment.query import activity
    from qrs.strategy.query.market_review import review_price_batch

    calls = []

    def fill(key, symbol, day, side):
        """使用可独立验算的成交日和原始标的身份。"""
        return dict(
            event_id=str(key),
            kind="fill",
            session_date=day,
            at=day + "T19:00:00Z",
            instrument_id=symbol,
            side=side,
        )

    first, last = "2024-01-10", "2024-01-11"
    rows = [fill(i, "A.SMART", first, "buy") for i in range(501)]
    rows.extend([rows[0], fill(502, "B", first, "buy"), fill(503, "B", last, "sell")])

    def source(query, run_id, *, detail):
        """记录一次请求内的解码次数。"""
        calls.append((run_id, detail))
        return dict(
            scope="portfolio", evidence={"fills": {"state": "complete"}}, rows=rows
        )

    def closes(symbol, start, end):
        """第二个标的只有后一天的价格。"""
        days = [first, last] if symbol == "A" else [last]
        return dict(
            symbol=symbol,
            currency="USD",
            prices=[dict(date=day, at=day + "T21:00:00Z", close=10) for day in days],
        )

    def batch():
        """每次新请求都创建独立的成交读取器。"""
        return review_price_batch(
            None,
            dict(symbols=["A", "B"], read_closes=closes, price_adjustment="none"),
            ["A", "B"],
            "1d",
            read_activity=activity.price_activity(None, "run"),
        )

    monkeypatch.setattr(activity, "_activity_source", source)
    result = batch()
    assert not result["errors"]
    a, b = (result["paths"][key]["prices"] for key in ("A", "B"))
    assert a[0]["buy_count"] == 501 and "buy_count" not in a[1]
    assert b[0]["sell_count"] == 1 and b[0]["buy_count"] == 0
    assert calls == [("run", False)]
    rows.append(fill(503, "B", last, "buy"))
    assert "冲突" in batch()["paths"]["B"]["trade_reason"]


def test_review_exchange_segments():
    """夏令时切换、缩短交易日和午休均按交易所会话还原。"""
    from qrs.data.query.candles import session_segments

    us = Object(calendar="XNYS")
    fri, mon = session_segments(us, "2024-03-08", "2024-03-11")
    assert (fri[1].hour, mon[1].hour) == (14, 13)
    assert session_segments(us, "2024-11-29", "2024-11-29")[0][2].hour == 18
    am, pm = session_segments(Object(calendar="XHKG"), "2024-03-11", "2024-03-11")
    assert am[0] == pm[0] and (am[2].hour, pm[1].hour) == (4, 5)
