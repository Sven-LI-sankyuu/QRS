"""用公开时间、价格和隔离身份验收固定输入、发布切换与只读投影。"""

from copy import deepcopy
from types import SimpleNamespace as Object

import pytest

from qrs.api.public_view import mask_workspace
from qrs.deployment.query.market_review import deployment_review_source
from qrs.deployment.releases.replay import _digest, check_input, check_journal
from qrs.strategy.indicator_overlays import decision_overlays
from qrs.strategy.query.review_indicators import frozen_lines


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
        "qrs.deployment.query.market_review.frozen_feed_contract",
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
        _rows=lambda _, kind, p: (
            []
            if kind == "snapshots"
            else [
                dict(kind="decision_record", payload=r, recorded_at=r["decision_at"])
                for r in records
            ]
        ),
    )
    caps, source, _ = deployment_review_source(query, "demo", 12)
    assert caps.symbols == ["A", "B"] and caps.input_versions == [a, b] and caps.reason
    assert len(source["evidence"]) == 3
    old, _, _ = deployment_review_source(query, "demo", 9)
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
    raw = dict(
        login_path="/login",
        account=dict(
            account_id="12345678", equity=1234.56, positions=[dict(quantity=15)]
        ),
        auth=dict(api_key="ABCdef123", password="private"),
        notes="12345678 ABCdef123 DU1234567",
    )
    out = mask_workspace(raw)
    assert all(
        k not in str(out) for k in ("12345678", "ABCdef123", "private", "DU1234567")
    )
    assert (
        out["account"]["equity"] == 1234.56
        and out["account"]["positions"][0]["quantity"] == 15
    )
    assert out["login_path"] == "/login"
