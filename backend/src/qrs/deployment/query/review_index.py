"""读取观察发布时的复盘索引，按证券加载证据，保留当前来源许可核对。"""

from copy import deepcopy
from types import SimpleNamespace

import pandas as pd

from qrs.data.query.candles import daily_market_reference, feed_candles
from qrs.data.research.input import frozen_feed_contract
from qrs.deployment.observation.review_index import (
    context_identity,
    index_directory,
    read_object,
    read_review_index,
    retained_view,
    review_identity,
)
from qrs.io import file_identity
from qrs.strategy.query.review_models import CandleBar, ReviewCapabilities


def review_observation(query, deployment_id, revision):
    """固定已打开复盘的原件引用。展示代轮换后仍按原摘要读取，不缓存账户权限或交易状态。"""
    if revision is None:
        return query.published(deployment_id)
    root = index_directory(query.settings, deployment_id)
    context = context_identity(query.settings, deployment_id)

    def locate():
        """复用发布者留存的观察对象，首次定位必须仍能通过正式观察查询。"""
        published = query.published(deployment_id, revision)
        digest = review_identity(published)
        return dict(
            revision=revision,
            observation_sha256=digest,
            observation=dict(file=f"objects/{digest}.json", sha256=digest),
        )

    # 与账户视图一起保留，逐标的价格分区不能挤掉当前页面的观察引用。
    pointer = query._history.result(
        ("view", "review-observation", deployment_id, context, revision), locate
    )
    if not (root / pointer["observation"]["file"]).is_file():
        return query.published(deployment_id, revision)
    return retained_view(root, deployment_id, pointer)


def _object(query, root, reference):
    """每次核对当前工件，再复用同身份的解码结果。"""
    from qrs.data.assets.paths import open_verified_dataset_file

    path = root / reference["file"]
    with open_verified_dataset_file(
        root, reference["file"], reference["sha256"], reuse_digest=True
    ):
        pass
    return query._history.result(
        ("review-index-object", path, file_identity(path), reference["sha256"]),
        lambda: read_object(root, reference),
    )


def indexed_review_source(query, deployment_id, published):
    """一次选择固定索引，能力与所有后续价格请求沿用相同观察。"""
    root, manifest = read_review_index(query.settings, deployment_id, published)
    caps = ReviewCapabilities.model_validate(manifest["capabilities"])
    if "1d" in caps.intervals:
        caps.default_interval = "1d"
    journal_refs = set(manifest["journal_refs"])
    for ref in caps.input_versions:
        if ref not in journal_refs:
            frozen_feed_contract(
                query.settings, ref, require_research=False, symbols=caps.symbols
            )
    if not caps.available:
        return caps, None, published
    if (
        journal_refs
        and caps.native_interval == "1m"
        and "1d" in caps.intervals
        and caps.through
    ):
        caps.daily_reference = daily_market_reference(
            query.settings,
            calendar=caps.calendar,
            timezone=caps.timezone,
            currency=caps.price_currency,
            adjustment=caps.price_adjustment,
            through=caps.through,
        )
    source = {**caps.model_dump(), "journal_contracts": dict.fromkeys(journal_refs)}

    def data(symbol):
        """只取当前选择证券的发布对象，其他证券的失败不扩大影响范围。"""
        if symbol not in caps.symbols or symbol not in manifest["prices"]:
            raise ValueError("请求证券不在已发布复盘范围内")
        entry = manifest["prices"][symbol]
        result = dict(
            evidence=[],
            actual=[],
            bars=[],
            contracts={},
            times=[],
            path=dict(
                symbol=symbol, currency=caps.price_currency or "计价币未知", prices=[]
            ),
        )
        for reference in entry["parts"]:
            value = _object(query, root, reference)
            for name in ("evidence", "actual", "bars", "times"):
                result[name].extend(value[name])
            result["contracts"].update(value["contracts"])
            result["path"]["prices"].extend(value["prices"])
        result["bars"].sort(key=lambda bar: bar["open_at"])
        if entry["path_error"] is not None:
            result["path_error"] = entry["path_error"]
        return result

    def price_source(symbol, interval):
        """市场日线独立读取；其他周期只使用本次部署实际收到的原件。"""
        if interval == "1d" and caps.daily_reference:
            feed, version = caps.daily_reference.split("@")
            instance = query.registry.bounded(deployment_id)
            return {
                **caps.model_dump(),
                "instrument_id": symbol,
                "feed_id": feed,
                "feed_revision": version,
                "input_versions": [],
                "intervals": ["1d"],
                "native_interval": "1d",
                "start": pd.Timestamp(instance.started_at).isoformat(),
                "end": caps.through,
            }
        value = data(symbol)
        evidence = {
            (symbol, pd.Timestamp(at)): (
                release,
                ref,
                pd.Timestamp(end),
                pd.Timestamp(visible),
            )
            for at, release, ref, end, visible in value["evidence"]
        }
        return {
            **caps.model_dump(),
            "instrument_id": symbol,
            "input_versions": sorted({claim[1] for claim in evidence.values()}),
            "evidence": evidence,
            "actual_bars": {
                (symbol, pd.Timestamp(at)): tuple(prices)
                for at, *prices in value["actual"]
            },
            "journal_contracts": {
                ref: SimpleNamespace(**contract)
                for ref, contract in value["contracts"].items()
            },
        }

    def page(symbol, interval, start, end, *, daily_cache=None):
        """按用户指定的新窗口聚合既有证据，不扫描原始策略日志。"""
        return feed_candles(
            query.settings,
            price_source(symbol, interval),
            interval=interval,
            start=start,
            end=end,
            direction="forward",
            limit=2000,
            _daily_cache=daily_cache,
        )

    def read_fills(**filters):
        """复用已经选定的观察，避免长查询期间重新定位当前观察。"""
        return indexed_fills(query, deployment_id, published, filters)

    def path(symbol, *, trades):
        """默认原生走势直接消费发布结果，成交归属另由同代索引提供。"""
        value = data(symbol)
        if "path_error" in value:
            raise ValueError(value["path_error"])
        result = deepcopy(value["path"])
        if not trades:
            return result, None, None
        bars = [CandleBar.model_validate(row) for row in value["bars"]]
        by_time = {row["at"]: row for row in result["prices"]}
        quotes = []
        for bar in bars:
            at = max(
                pd.Timestamp(bar.close_at),
                pd.Timestamp(bar.available_at or bar.close_at),
            )
            quotes.append(by_time[at.ceil("s").isoformat()])
        return result, bars, quotes

    def times(symbol):
        """公共比较起点使用发布时验证的有效时间轴。"""
        value = data(symbol)
        if "path_error" in value:
            raise ValueError(value["path_error"])
        return value["times"], len(value["path"]["prices"])

    source.update(
        read_price_page=page, read_price_source=price_source, read_fills=read_fills
    )
    if journal_refs:
        source.update(read_price_path=path, read_observation_times=times)
    return caps, source, published


def indexed_fills(query, deployment_id, published, filters):
    """默认观察截止的成交从已核对归属读取，外部报表仍按当前原件核验。"""
    from qrs.deployment.observation.statement_sources import performance_facts
    from qrs.strategy.query.activity import activity_response

    root, manifest = read_review_index(query.settings, deployment_id, published)
    instance = query.registry.bounded(deployment_id)
    cutoff = pd.Timestamp(published["generated_at"])
    if instance.end_exclusive is not None:
        cutoff = min(
            cutoff, pd.Timestamp(instance.end_exclusive) - pd.Timedelta(microseconds=1)
        )
    performance_facts(
        query.settings,
        instance,
        [
            row
            for row in published.get("statement_sources", [])
            if pd.Timestamp(row["received_at"]) <= cutoff
        ],
    )
    facts = deepcopy(_object(query, root, manifest["fills"]))
    return activity_response(
        deployment_id,
        published["revision"],
        published.get("activity_scope", "unknown"),
        **facts,
        **filters,
    )
