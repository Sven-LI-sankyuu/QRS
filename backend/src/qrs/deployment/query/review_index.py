"""读取观察发布时的复盘索引，按证券加载证据，保留当前来源许可核对。"""

from copy import deepcopy
from types import SimpleNamespace

import pandas as pd

from qrs.data.query.candles import feed_candles
from qrs.data.research.input import frozen_feed_contract
from qrs.deployment.observation.review_index import read_object, read_review_index
from qrs.io import file_identity
from qrs.strategy.query.review_models import CandleBar, ReviewCapabilities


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
    journal_refs = set(manifest["journal_refs"])
    for ref in caps.input_versions:
        if ref not in journal_refs:
            frozen_feed_contract(
                query.settings, ref, require_research=False, symbols=caps.symbols
            )
    if not caps.available:
        return caps, None, published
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

    def price_source(symbol):
        """把冻结的规范证据还原为现有聚合入口，保留原时间精度。"""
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

    def page(symbol, interval, start, end):
        """按用户指定的新窗口聚合既有证据，不扫描原始策略日志。"""
        return feed_candles(
            query.settings,
            price_source(symbol),
            interval=interval,
            start=start,
            end=end,
            direction="forward",
            limit=2000,
        )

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

    source.update(read_price_page=page, read_price_source=price_source)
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
