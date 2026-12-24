"""离线读取精确 SEC 财务版本并按历史决策时刻选择已公开数字。

每次读取核验完成清单；原报和最新已知政策分开，期间净额、累计额和时点值
保持独立。季度推导及过去十二个月计算要求可兼容的完整来源链。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

KEYS = ["cik", "metric", "period_start", "period_end", "unit"]


def load_metrics(path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    """核验 SEC 身份、研究审计和所有工件，返回冻结指标表。"""
    from qrs.data.pipelines.ingestion import _validated_snapshot, _verify_files

    manifest, quality = _validated_snapshot(path)
    if (
        manifest["request"]["query"]["kind"] != "sec_financial"
        or quality.get("research_ready") is not True
    ):
        raise ValueError("SEC 读取要求通过专用研究审计的财务版本")
    tables = []
    for entry in manifest["entries"]:
        _verify_files(path, entry)
        table = pd.read_parquet(
            path / "chunks" / f"{entry['chunk']['key']}.metrics.parquet"
        )
        table["first_disclosure_verified"] = verify_first_disclosures(
            path, entry, table
        )
        tables.append(table)
    frame = pd.concat(tables, ignore_index=True)
    frame["available_at"] = pd.to_datetime(frame["available_at"], utc=True)
    for key in ("source_id", "dataset_id", "revision"):
        frame[key] = manifest[key]
    return frame, manifest


def select_as_of(
    frame: pd.DataFrame,
    manifest: dict[str, Any],
    decision_at: str | pd.Timestamp,
    policy: str = "latest_known",
    metrics: list[str] | None = None,
) -> pd.DataFrame:
    """选择决策时已公开的每个期间版本，接受时间之后的修订不会回填。"""
    decision = pd.Timestamp(decision_at)
    if decision.tzinfo is None:
        raise ValueError("SEC 决策时间必须包含时区")
    decision = decision.tz_convert("UTC")
    query = manifest["request"]["query"]
    if (
        not pd.Timestamp(query["start"], tz="UTC")
        <= decision
        < pd.Timestamp(query["end_exclusive"], tz="UTC")
    ):
        raise ValueError("SEC 决策时刻超出冻结申报覆盖")
    if policy not in {"latest_known", "first_disclosed"}:
        raise ValueError("SEC 版本选择政策无效")
    if metrics is not None and (
        not metrics
        or len(set(metrics)) != len(metrics)
        or set(metrics) - set(frame["metric"])
    ):
        raise ValueError("SEC 指标选择为空、重复或超出已保存指标")
    result = frame.loc[frame["available_at"].le(decision)].copy()
    if metrics is not None:
        result = result.loc[result["metric"].isin(metrics)]
    if result["status"].ne("valid").any():
        raise ValueError("SEC 所选事实存在来源冲突")
    result = result.sort_values(
        [*KEYS, "available_at", "accession_number"], na_position="first"
    )
    if result.duplicated([*KEYS, "available_at"], keep=False).any():
        raise ValueError("SEC 同时刻同一期间存在多个申报版本，需明确审核")
    result = result.drop_duplicates(
        KEYS, keep="last" if policy == "latest_known" else "first"
    )
    if (
        policy == "first_disclosed"
        and not result.empty
        and (
            "first_disclosure_verified" not in result
            or not result["first_disclosure_verified"].all()
        )
    ):
        raise ValueError(
            "首次披露位于冻结申报范围之外或身份未核实，不能把窗口内首次出现当成原报"
        )
    result["decision_at"] = decision
    return result.reset_index(drop=True)


def verify_first_disclosures(
    path: Path, entry: dict[str, Any], metrics: pd.DataFrame
) -> list[bool]:
    """与完整公司事实记录核对首次申报，范围外原报和同日歧义明确拒绝。"""
    from qrs.data.sources.us.sec.sec import METRICS
    from qrs.data.sources.us.sec.sec_transport import load_api

    cik = entry["chunk"]["subject"]
    original = load_api(path, {"path": f"sec/{cik}/companyfacts.json"})
    earliest = {}
    reverse = {
        concept: metric for metric, concepts in METRICS.items() for concept in concepts
    }
    for concept, data in original["facts"].get("us-gaap", {}).items():
        metric = reverse.get(concept)
        if metric is None:
            continue
        for unit, observations in data["units"].items():
            for row in observations:
                if row["form"] not in {"10-K", "10-K/A", "10-Q", "10-Q/A"}:
                    continue
                key = (metric, row.get("start"), row["end"], unit)
                previous = earliest.get(key)
                if previous is None or row["filed"] < previous[0]:
                    earliest[key] = (row["filed"], {row["accn"]})
                elif row["filed"] == previous[0]:
                    previous[1].add(row["accn"])
    return [
        len(
            earliest[
                (row["metric"], row["period_start"], row["period_end"], row["unit"])
            ][1]
        )
        == 1
        and row["accession_number"]
        in earliest[
            (row["metric"], row["period_start"], row["period_end"], row["unit"])
        ][1]
        for row in metrics.to_dict("records")
    ]


def read_as_of(
    path: Path,
    decision_at: str,
    policy: str = "latest_known",
    metrics: list[str] | None = None,
) -> pd.DataFrame:
    """从不可变本地版本获取可知事实，无网络请求。"""
    frame, manifest = load_metrics(path)
    return select_as_of(frame, manifest, decision_at, policy, metrics)


def derive_quarters(selected: pd.DataFrame) -> pd.DataFrame:
    """从同一申报内的兼容累计额差分单季，保留两份事实 ID。"""
    parts = [selected.loc[selected["period_basis"].eq("quarter")].copy()]
    for _, group in selected.loc[
        selected["period_basis"].isin(["quarter", "year_to_date", "annual"])
        & ~selected["metric"].str.startswith("eps_")
    ].groupby(["cik", "metric", "unit", "period_start", "accession_number"]):
        group = group.sort_values("period_end")
        for previous, current in zip(
            group.to_dict("records"), group.to_dict("records")[1:], strict=False
        ):
            days = (
                pd.Timestamp(current["period_end"])
                - pd.Timestamp(previous["period_end"])
            ).days
            if not 70 <= days <= 105:
                continue
            row = dict(current)
            row.update(
                period_start=(
                    pd.Timestamp(previous["period_end"]) + pd.Timedelta(days=1)
                )
                .date()
                .isoformat(),
                period_basis="quarter",
                value=str(Decimal(current["value"]) - Decimal(previous["value"])),
                derivation="compatible_cumulative_difference",
                raw_fact_ids=json.dumps(
                    sorted(
                        set(
                            json.loads(previous["raw_fact_ids"])
                            + json.loads(current["raw_fact_ids"])
                        )
                    )
                ),
            )
            parts.append(pd.DataFrame([row]))
    frame = pd.concat(parts, ignore_index=True)
    if frame.empty:
        return frame
    return frame.drop_duplicates(KEYS).reset_index(drop=True)


def derive_ttm(quarters: pd.DataFrame) -> pd.DataFrame:
    """四个连续且币种一致的单季齐全才汇总过去十二个月。"""
    rows = []
    if not quarters["period_basis"].eq("quarter").all():
        raise ValueError("TTM 输入必须全部为单季净额")
    for _, group in quarters.groupby(["cik", "metric", "unit", "currency"]):
        if group["metric"].iloc[0].startswith("eps_"):
            raise ValueError("每股收益涉及加权股数，首批禁止直接四季相加")
        records = group.sort_values("period_end").to_dict("records")
        for i in range(3, len(records)):
            window = records[i - 3 : i + 1]
            if any(
                pd.Timestamp(right["period_start"])
                != pd.Timestamp(left["period_end"]) + pd.Timedelta(days=1)
                for left, right in zip(window, window[1:], strict=False)
            ):
                continue
            row = dict(window[-1])
            row.update(
                period_start=window[0]["period_start"],
                period_basis="ttm",
                value=str(sum(Decimal(item["value"]) for item in window)),
                available_at=max(item["available_at"] for item in window),
                derivation="four_contiguous_quarters",
                raw_fact_ids=json.dumps(
                    sorted(
                        {
                            fact
                            for item in window
                            for fact in json.loads(item["raw_fact_ids"])
                        }
                    )
                ),
            )
            rows.append(row)
    return pd.DataFrame(rows, columns=quarters.columns)


def align_asset_growth(
    settings: Any, reference: Any, frames: dict[str, pd.DataFrame], max_age_days: int
) -> dict[str, pd.DataFrame]:
    """对齐发行人资产同比增长至真实日线决策网格，并附申报和原始事实。"""
    from qrs.data.assets.paths import resolve_dataset

    path = resolve_dataset(settings, "sec", reference.dataset_id, reference.revision)
    metrics, manifest = load_metrics(path)
    query = manifest["request"]["query"]
    if query["availability_policy"] != reference.availability_policy:
        raise ValueError("SEC 辅助引用的公开延迟规则不匹配")
    relations = {item["instrument_id"]: item for item in query["issuers"]}
    output = {}
    for symbol, frame in frames.items():
        identifier = f"us_equity:{symbol}"
        if identifier not in relations:
            raise ValueError(f"SEC 缺少 {identifier} 的发行人关系")
        relation = relations[identifier]
        source = metrics.loc[
            metrics["cik"].eq(relation["cik"]) & metrics["metric"].eq("total_assets")
        ]
        if source.empty:
            raise ValueError(f"SEC {symbol} 没有可研究的资产事实")
        values, availability, source_ids, accessions = [], [], [], []
        for row in frame.to_dict("records"):
            decision = pd.Timestamp(row.get("decision_at", row["datetime"]))
            if (
                not pd.Timestamp(relation["valid_from"], tz="UTC")
                <= decision
                < pd.Timestamp(relation["valid_to"], tz="UTC")
            ):
                raise ValueError("SEC 决策时刻超出证券关系区间")
            known = select_as_of(
                source, manifest, decision, reference.version_policy, ["total_assets"]
            )
            known = known.sort_values("period_end")
            value, available, ids, filings = None, None, [], []
            if not known.empty:
                current = known.iloc[-1]
                differences = (
                    pd.Timestamp(current["period_end"])
                    - pd.to_datetime(known["period_end"])
                ).dt.days
                previous = known.loc[differences.between(350, 385)]
                if len(previous) > 1:
                    raise ValueError("SEC 资产同比对应多个基期，需核实期间")
                if (
                    len(previous) == 1
                    and (decision - pd.Timestamp(current["period_end"], tz="UTC")).days
                    <= max_age_days
                ):
                    previous = previous.iloc[0]
                    denominator = Decimal(previous["value"])
                    if denominator <= 0:
                        raise ValueError("SEC 资产增长基期必须为正")
                    value = float(Decimal(current["value"]) / denominator - 1)
                    available = max(current["available_at"], previous["available_at"])
                    ids = sorted(
                        set(
                            json.loads(current["raw_fact_ids"])
                            + json.loads(previous["raw_fact_ids"])
                        )
                    )
                    filings = [
                        current["accession_number"],
                        previous["accession_number"],
                    ]
            values.append(value)
            availability.append(available)
            source_ids.append(json.dumps(ids))
            accessions.append(json.dumps(filings))
        enriched = frame.copy()
        enriched["sec_asset_growth"] = values
        enriched["sec_available_at"] = pd.to_datetime(availability, utc=True)
        enriched["sec_raw_fact_ids"] = source_ids
        enriched["sec_accessions"] = accessions
        enriched["sec_revision"] = reference.revision
        output[symbol] = enriched
    return output
