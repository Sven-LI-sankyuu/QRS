"""在复盘发布前冻结证据与原生走势，网页只读取按证券拆分的不可变工件。

索引由准确观察内容寻址；历史观察通过显式命令重建，查询不触发计算或写入。
账户事实与交易日志保持原样，复盘工件只服务展示。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from types import SimpleNamespace

import pandas as pd

from qrs.data.assets.feed_batches import immutable_bytes
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.deployment.observation.review_activity import activity_facts
from qrs.deployment.observation.review_source import _review_evidence
from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.strategy.query.market_review import has_intraday_observations, review_prices
from qrs.strategy.query.review_models import ReviewCapabilities

SCHEMA_VERSION = 1


def _json_default(value):
    """只规范已知模型和时间，未知对象明确失败。"""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"复盘工件包含未知类型：{type(value).__name__}")


def _bytes(value):
    """业务内容使用确定顺序，数值和时间保持原精度。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        default=_json_default,
    ).encode()


def review_identity(published):
    """绑定已验证的完整观察内容，旧版本和同水位不同事实不会共用索引。"""
    return hashlib.sha256(_bytes(published)).hexdigest()


def context_identity(settings, deployment_id):
    """部署结束边界或正式身份改变后，旧编译不能扩大当前可读范围。"""
    from qrs.deployment.definition.deployment_registry import Deployments

    instance = Deployments(settings).bounded(deployment_id)
    return hashlib.sha256(_bytes(instance.model_dump(mode="json"))).hexdigest()


def index_identity(settings, deployment_id, published, *, context=None):
    """准确观察、当前业务边界与格式共同确定一次可重建索引。"""
    return hashlib.sha256(
        _bytes(
            dict(
                observation=review_identity(published),
                context=context or context_identity(settings, deployment_id),
                schema=SCHEMA_VERSION,
            )
        )
    ).hexdigest()


def index_directory(settings, deployment_id):
    """索引沿用部署观察的存储与生命周期。"""
    from qrs.deployment.definition.deployment_registry import Deployments

    identity = Deployments(settings).directory(deployment_id).name
    return settings.storage_root / "deployment_views" / identity / "review"


def _save_object(root, value):
    """相同内容只保留一份，已存在的不同内容不能覆盖。"""
    content = _bytes(value)
    digest = hashlib.sha256(content).hexdigest()
    relative = f"objects/{digest}.json"
    immutable_bytes(root / relative, content)
    return dict(file=relative, sha256=digest)


def read_object(root, reference):
    """每次读取核对完整工件摘要，不能只信文件名。"""
    with open_verified_dataset_file(
        root, reference["file"], reference["sha256"], reuse_digest=True
    ) as handle:
        return json.load(handle)


def read_review_index(settings, deployment_id, published):
    """缺少发布前索引时明确报错，浏览请求不重建或回放交易日志。"""
    root = index_directory(settings, deployment_id)
    identity = review_identity(published)
    receipt_path = (
        root
        / "generations"
        / (index_identity(settings, deployment_id, published) + ".json")
    )
    if not receipt_path.is_file():
        raise FileNotFoundError(
            "该观察缺少复盘索引，请执行 qrs deployment build-review-index "
            f"{deployment_id} --revision {published['revision']}"
        )
    receipt = read_json(receipt_path)
    manifest = read_object(root, receipt)
    if (
        manifest["schema_version"] != SCHEMA_VERSION
        or manifest["observation_sha256"] != identity
        or manifest["deployment_id"] != deployment_id
        or manifest["revision"] != published["revision"]
        or manifest["context_sha256"] != context_identity(settings, deployment_id)
    ):
        raise ValueError("复盘索引与固定观察身份不符")
    return root, manifest


def _price_evidence(source, symbol):
    """按证券提取已核验的规范证据，避免无关证券追加使全部走势重算。"""
    result = dict(
        evidence=[
            [at, *claim]
            for (item, at), claim in source["evidence"].items()
            if item == symbol
        ],
        actual=[
            [at, *values]
            for (item, at), values in source["actual_bars"].items()
            if item == symbol
        ],
        contracts={},
    )
    refs = {row[2] for row in result["evidence"]}
    result["contracts"] = {
        ref: vars(contract)
        for ref, contract in source["journal_contracts"].items()
        if ref in refs
    }
    return result


def _price_object(settings, source, symbol, result):
    """冻结单证券来源及默认原生走势，其他窗口继续按该证据聚合。"""
    from qrs.data.query.candles import feed_candles
    from qrs.strategy.query.market_review import select_instrument

    selected = {
        **select_instrument(source, symbol),
        "evidence": {
            (symbol, pd.Timestamp(at)): (
                release,
                ref,
                pd.Timestamp(end),
                pd.Timestamp(visible),
            )
            for at, release, ref, end, visible in result["evidence"]
        },
        "actual_bars": {
            (symbol, pd.Timestamp(at)): tuple(values)
            for at, *values in result["actual"]
        },
        "journal_contracts": {
            ref: SimpleNamespace(**contract)
            for ref, contract in result["contracts"].items()
        },
        "input_versions": sorted({row[2] for row in result["evidence"]}),
    }
    bars = []

    def page(instrument, interval, start, end, *, daily_cache=None):
        """保存构建走势真正消费的原生柱，保留可知时刻和缺口。"""
        value = feed_candles(
            settings,
            selected,
            interval=interval,
            start=start,
            end=end,
            direction="forward",
            limit=2000,
            _daily_cache=daily_cache,
        )
        bars.extend(value["bars"])
        return value

    # 默认全窗口的原生走势在发布阶段完成；超预算保留该证券的明确错误。
    if source["journal_contracts"]:
        try:
            path = review_prices(
                settings,
                {**selected, "read_price_page": page},
                symbol,
                source["native_interval"],
            )
        except ValueError as error:
            result["path_error"] = str(error)
        else:
            result.update(path=path, bars=bars)
            result["times"] = [
                int(pd.Timestamp(row["at"]).timestamp())
                for row in path["prices"]
                if row["close"] is not None
            ]
    return result


def _save_prices(root, value):
    """按实际时间拆分证券工件，后续观察只新增变化日，旧日对象继续共用。"""
    parts = {}

    def part(at):
        """按 UTC 日期稳定组织可重建对象，保留原始会话与可知时刻。"""
        day = pd.Timestamp(at).tz_convert("UTC").date().isoformat()
        return parts.setdefault(
            day,
            dict(evidence=[], actual=[], bars=[], prices=[], times=[], contracts={}),
        )

    for row in value["evidence"]:
        target = part(row[0])
        target["evidence"].append(row)
        if row[2] in value["contracts"]:
            target["contracts"][row[2]] = value["contracts"][row[2]]
    for row in value["actual"]:
        part(row[0])["actual"].append(row)
    for row in value.get("bars", []):
        part(
            max(
                pd.Timestamp(row["close_at"]),
                pd.Timestamp(row["available_at"] or row["close_at"]),
            )
        )["bars"].append(row)
    for row in value.get("path", {}).get("prices", []):
        target = part(row["at"])
        target["prices"].append(row)
        if row["close"] is not None:
            target["times"].append(int(pd.Timestamp(row["at"]).timestamp()))
    return dict(
        parts=[
            dict(day=day, **_save_object(root, item))
            for day, item in sorted(parts.items())
        ],
        path_error=value.get("path_error"),
        native_path="path" in value,
    )


def _pending_visibility(query, deployment_id, published, cutoff):
    """记录已取得但本观察尚不可见的时间屏障，越过屏障后必须重新编译。"""
    moments = []
    for path in (query.root / deployment_id / "history").glob("*/events.parquet"):
        for row in query._history.partition(path)[1]:
            mark = published["source_watermarks"].get(row["source_run_id"])
            if mark is None or row["source_sequence"] > mark["sequence"]:
                continue
            body = row.get("payload", {})
            for value in (
                row.get("observed_at"),
                row.get("recorded_at"),
                row.get("broker_at"),
                row.get("at"),
                body.get("decision_at"),
            ):
                if value and pd.Timestamp(value) > cutoff:
                    moments.append(value)
    moments.extend(
        row["received_at"]
        for row in published.get("statement_sources", [])
        if pd.Timestamp(row["received_at"]) > cutoff
    )
    return min(moments, key=pd.Timestamp) if moments else None


def build_review_index(
    query, deployment_id, published, *, previous=None, rebuild=False, generation=None
):
    """在复盘单写者内完成工件，相同输入复用价格和成交对象。"""
    from qrs.brokers.accounts.account_snapshots import (
        snapshot_available,
        unique_account_snapshots,
    )
    from qrs.deployment.observation.statement_sources import performance_facts

    root = index_directory(query.settings, deployment_id)
    identity = review_identity(published)
    context_sha = context_identity(query.settings, deployment_id)
    receipt_path = (
        root
        / "generations"
        / (
            index_identity(
                query.settings, deployment_id, published, context=context_sha
            )
            + ".json"
        )
    )
    if receipt_path.exists() and not rebuild:
        manifest = read_review_index(query.settings, deployment_id, published)[1]
        publish_ready(query, deployment_id, published, manifest, generation=generation)
        return manifest
    instance = query.registry.bounded(deployment_id)
    if (
        hashlib.sha256(_bytes(instance.model_dump(mode="json"))).hexdigest()
        != context_sha
    ):
        raise ValueError("复盘准备期间部署边界变化")
    cutoff = pd.Timestamp(published["generated_at"])
    if instance.end_exclusive is not None:
        cutoff = min(
            cutoff, pd.Timestamp(instance.end_exclusive) - pd.Timedelta(microseconds=1)
        )
    if previous is None and (root / "latest.json").exists():
        ready = read_json(root / "latest.json")
        if ready["revision"] <= published["revision"]:
            previous = retained_view(root, deployment_id, ready)
    previous_index = None
    if previous is not None:
        try:
            _, previous_index = read_review_index(
                query.settings, deployment_id, previous
            )
        except FileNotFoundError:
            pass
    marks = published["source_watermarks"]
    price_key = hashlib.sha256(
        _bytes(
            dict(
                journals={k: v for k, v in marks.items() if k.startswith("journal:")},
                instance=instance.model_dump(mode="json"),
                symbols=published.get("review_symbols", []),
            )
        )
    ).hexdigest()
    fill_key = hashlib.sha256(
        _bytes(
            dict(
                price_key=price_key,
                statements=marks.get("broker-statements"),
                official=published.get("statement_sources", []),
            )
        )
    ).hexdigest()
    pending = previous_index.get("pending_visibility_at") if previous_index else None
    clock_valid = pending is None or cutoff < pd.Timestamp(pending)
    reuse_prices = (
        previous_index is not None
        and clock_valid
        and previous_index["price_key"] == price_key
    )
    reuse_fills = (
        previous_index is not None
        and clock_valid
        and previous_index["fill_key"] == fill_key
    )
    reuse_prices = reuse_prices and clock_valid
    reuse_fills = reuse_fills and clock_valid
    snapshots = query._rows(deployment_id, "snapshots", published)
    rows = (
        query._rows(deployment_id, "events", published)
        if not (reuse_prices and reuse_fills)
        else []
    )
    caps = ReviewCapabilities(
        source_id=deployment_id,
        revision=str(published["revision"]),
        available=False,
        account_only=not instance.strategy_id
        or published["execution_view"].get("observation_source") == "statement",
        currency=instance.currency,
        scope=published.get("activity_scope", "unknown"),
        symbols=sorted(published.get("review_symbols", [])),
        through=cutoff.isoformat(),
    )
    if reuse_prices:
        caps = ReviewCapabilities.model_validate(previous_index["capabilities"])
        caps.revision, caps.through = str(published["revision"]), cutoff.isoformat()
        observed = sorted(
            {
                pd.Timestamp(r["at"])
                for r in unique_account_snapshots(
                    [
                        r
                        for r in snapshots
                        if snapshot_available(r, cutoff.to_pydatetime())
                    ]
                )
                if r["account"].get("equity") is not None
                and pd.Timestamp(r["at"]) <= cutoff
            }
        )
        caps.has_intraday_equity = has_intraday_observations(
            observed, instance.calendar, instance.timezone
        )
        caps.intraday_equity_reason = (
            None if caps.has_intraday_equity else "本代没有真实日内账户权益观测"
        )
        prices, journal_refs = previous_index["prices"], previous_index["journal_refs"]
    else:
        caps, source = _review_evidence(
            query,
            instance,
            caps,
            cutoff,
            set(caps.symbols),
            snapshots,
            rows,
            (identity,),
        )
        prices = {}
        journal_refs = list(source["journal_contracts"]) if source else []
        if source:
            for symbol in caps.symbols:
                value = _price_evidence(source, symbol)
                input_sha = hashlib.sha256(_bytes(value)).hexdigest()
                prior = previous_index["prices"].get(symbol) if previous_index else None
                if prior is not None and prior.get("input_sha256") == input_sha:
                    prices[symbol] = prior
                else:
                    prices[symbol] = {
                        **_save_prices(
                            root, _price_object(query.settings, source, symbol, value)
                        ),
                        "input_sha256": input_sha,
                    }
    if reuse_fills:
        fills = previous_index["fills"]
    else:
        _, official = performance_facts(
            query.settings,
            instance,
            [
                row
                for row in published.get("statement_sources", [])
                if pd.Timestamp(row["received_at"]) <= cutoff
            ],
        )
        facts = activity_facts(
            deployment_id,
            instance,
            published,
            cutoff.to_pydatetime(),
            rows,
            official,
            dict(detail=True),
        )
        decisions = {
            row["decision_id"]: row["decision"]
            for row in facts["rows"]
            if row["kind"] == "decision" and row.get("decision") is not None
        }
        for row in facts["rows"]:
            if row["kind"] == "fill" and row.get("decision_id") in decisions:
                row["decision"] = decisions[row["decision_id"]]
        fills = _save_object(
            root,
            dict(
                evidence=facts["evidence"],
                rows=[r for r in facts["rows"] if r["kind"] == "fill"],
                diagnostics=facts["diagnostics"],
            ),
        )
    if not (reuse_prices and reuse_fills):
        pending = _pending_visibility(query, deployment_id, published, cutoff)
    if context_identity(query.settings, deployment_id) != context_sha:
        raise ValueError("复盘准备期间部署边界变化")
    manifest = dict(
        schema_version=SCHEMA_VERSION,
        context_sha256=context_sha,
        pending_visibility_at=pending,
        observation_sha256=identity,
        deployment_id=deployment_id,
        revision=published["revision"],
        source_watermarks=marks,
        capabilities=caps.model_dump(mode="json"),
        price_key=price_key,
        fill_key=fill_key,
        prices=prices,
        journal_refs=journal_refs,
        fills=fills,
    )
    reference = _save_object(root, manifest)
    # 最后才公开本观察的索引；故障留下的对象可供重试，读者看不到半个清单。
    atomic_json(receipt_path, reference)
    publish_ready(query, deployment_id, published, manifest, generation=generation)
    return manifest


def generation_name(query, deployment_id, published):
    """定位已核对的准确观察代，短期保留定位不持有耗时发布锁。"""
    identity = review_identity(published)
    generations = query.root / deployment_id / "generations"
    generation = next(
        (
            p.parent.name
            for p in generations.glob("*/view.json")
            if review_identity(read_json(p)) == identity
        ),
        None,
    )
    if generation is None:
        raise ValueError("复盘对应的观察代已经退场")
    return generation


def retained_view(root, deployment_id, ready):
    """旧发布者会回收展示代。仅按复盘指针和内容摘要读取其精确输入。"""
    from qrs.deployment.observation.observation_contracts import read_generation

    view = (
        read_object(root, ready["observation"])
        if "observation" in ready
        else read_generation(root.parent, generation=ready["generation"])
    )
    if (
        view["deployment_id"] != deployment_id
        or view["revision"] != ready["revision"]
        or review_identity(view) != ready["observation_sha256"]
    ):
        raise ValueError("复盘保留的账户观察与指针不符")
    return view


def publish_ready(query, deployment_id, published, manifest, *, generation=None):
    """仅把仍保留的准确观察标为可复盘，旧任务不能覆盖较新的准备结果。"""
    from qrs.storage.locking import exclusive_lock

    root = index_directory(query.settings, deployment_id)
    if context_identity(query.settings, deployment_id) != manifest["context_sha256"]:
        raise ValueError("复盘提交前部署边界变化")
    identity = review_identity(published)
    generation = generation or generation_name(query, deployment_id, published)
    observation = _save_object(root, published)
    with exclusive_lock(root / "ready.lock", wait=True):
        path = root / "latest.json"
        if (
            context_identity(query.settings, deployment_id)
            != manifest["context_sha256"]
        ):
            raise ValueError("复盘提交期间部署边界变化")
        prior = read_json(path) if path.exists() else None
        if (
            prior
            and prior["revision"] == published["revision"]
            and prior["observation_sha256"] != identity
        ):
            raise ValueError("同一账户版本出现不同复盘输入")
        if prior is None or prior["revision"] <= published["revision"]:
            atomic_json(
                path,
                dict(
                    revision=published["revision"],
                    generation=generation,
                    observation=observation,
                    observation_sha256=identity,
                    context_sha256=manifest["context_sha256"],
                ),
            )


def ready_revision(settings, deployment_id, published):
    """仅定位已准备候选；市场查询再核对工件，索引故障不遮蔽有效账户事实。"""
    root = index_directory(settings, deployment_id)
    if (
        root
        / "generations"
        / (index_identity(settings, deployment_id, published) + ".json")
    ).exists():
        return published["revision"]
    pointer = root / "latest.json"
    if not pointer.exists():
        return None
    try:
        ready = read_json(pointer)
        if ready["context_sha256"] != context_identity(settings, deployment_id):
            return None
        candidate = ready["revision"]
        if type(candidate) is not int or not 0 < candidate < published["revision"]:
            return None
        prior = retained_view(root, deployment_id, ready)
        read_review_index(settings, deployment_id, prior)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return candidate
