"""完整采集一次腾讯盘后榜单，校验重叠页及统计字段后发布观察快照。

接口没有历史业务日期和固定快照令牌，因此只接受采集当天盘后请求，明确
记录采集区间。残页不跨轮拼接，分页结果不提供可执行报价或交易资格。
"""

import json
import math
from datetime import UTC, date, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from qrs.data.assets.access import acquisition_scope, check_feed_access
from qrs.data.assets.feed_index import publication_versions
from qrs.data.assets.feed_merge import feed_root, merge_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.index import DataIndex
from qrs.data.instruments.calendar import calendar_for_range
from qrs.data.pipelines.ingestion import retain_raw_response
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.quality.feed_validation import snapshot_difference
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import sha256_file, write_json
from qrs.storage.locking import exclusive_lock

FEED_ID = "tencent.cn_breadth.snapshot"
URL = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"


def _number(value):
    """未知数值保持缺失，有限数值原样解析。"""
    if isinstance(value, bool):
        raise ValueError("TENCENT_INVALID_VALUE：价格或涨跌额不能为布尔值")
    if value in {None, "", "-", "--"}:
        return None
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("TENCENT_INVALID_VALUE：榜单含非有限数值")
    return result


# 同一声明用于重叠页比较和发布审计。涨速等附加字段仅存于采集证据。
AUDIT_FIELDS = {
    "code": None,
    "stock_type": None,
    "state": None,
    "zxj": _number,
    "zd": _number,
}


def normalize_snapshot(records, began, received):
    """限定响应明确标识的A股；参考价缺失和未知状态单列未知家数。"""
    rows = []
    for item in records:
        code = item["code"]
        # 腾讯 aStock 榜单中，北交所 920 号段返回 GP，不能将 GP 扩展到其他市场。
        stock_type = item["stock_type"]
        if (
            not isinstance(code, str)
            or len(code) != 8
            or code[:2] not in {"sh", "sz", "bj"}
            or not code.isascii()
            or not code[2:].isdigit()
            or not isinstance(stock_type, str)
            or not (
                stock_type in {"GP-A", "GP-A-CYB", "GP-A-KCB"}
                or (stock_type == "GP" and code.startswith("bj920"))
            )
        ):
            raise ValueError("TENCENT_SCOPE_MISMATCH：响应股票范围无法核验")
        close, change = _number(item["zxj"]), _number(item["zd"])
        reference = close - change if close is not None and change is not None else None
        state = item["state"]
        if state is not None and not isinstance(state, str):
            raise ValueError("TENCENT_INVALID_STATE：证券状态字段类型发生变化")
        if state == "S":
            direction = "suspended"
        elif state != "" or reference is None or reference <= 0 or close <= 0:
            direction = "unknown"
        else:
            direction = "up" if change > 0 else "down" if change < 0 else "flat"
        rows.append(
            dict(
                symbol=code,
                timestamp=began,
                available_at=received,
                collection_started_at=began,
                collection_finished_at=received,
                close=close,
                change=change,
                reference_price=reference,
                direction=direction,
                market=code[:2],
                source_state=state,
                stock_type=stock_type,
            )
        )
    return pd.DataFrame(rows)


def collect_snapshot(settings, session_date):
    """只在显式准备时取一次完整快照，同日有效发布可直接复用。"""
    session = date.fromisoformat(session_date)
    registry = DataIndex(settings)
    root = feed_root(settings, FEED_ID)
    with exclusive_lock(root / "collect.lock", wait=True):
        rows = publication_versions(registry, FEED_ID)
        for row in rows:
            from qrs.data.query.market_breadth import market_breadth

            if (
                row["start"] <= session_date < row["end_exclusive"]
                and market_breadth(settings, session_date, revision=row["revision"])
                is not None
            ):
                return dict(
                    feed_id=FEED_ID, revision=row["revision"], requests=0, reused=True
                )
        began = datetime.now(UTC)
        local = began.astimezone(ZoneInfo("Asia/Shanghai"))
        calendar = calendar_for_range("XSHG", session, session)
        if (
            local.date() != session
            or not calendar.is_session(session_date)
            or pd.Timestamp(began) < calendar.session_close(session_date)
        ):
            raise ValueError("腾讯榜单只能观察采集当天盘后的交易会话，历史日期缺失")
        run_id = "snapshot-" + uuid4().hex
        store = DataOpsStore(settings)
        evidence_path = settings.storage_root / "data_ops/runs" / run_id / "pages.json"
        store.record_run_start(
            run_id,
            "feed:" + FEED_ID,
            pipeline_id=None,
            source_id="tencent",
            trigger="manual",
            target_date=session_date,
            metadata={"feed_id": FEED_ID, "scope": "sh_sz_bj_a_share_observation"},
        )
        pages, seen, previous = [], {}, []
        observations = []
        total = None
        offset, count, overlap = 0, 200, 40
        try:
            with (
                acquisition_scope(settings, FEED_ID, [], all_symbols=True),
                build_http_session("tencent", settings) as client,
            ):
                while total is None or offset < total:
                    check_feed_access(settings, FEED_ID, "acquire")
                    params = dict(
                        _appver="11.17.0",
                        board_code="aStock",
                        sort_type="price",
                        direct="down",
                        offset=offset,
                        count=count,
                    )
                    with client.get(
                        URL,
                        params=params,
                        headers={"Referer": "https://stockapp.finance.qq.com/"},
                    ) as response:
                        response.raise_for_status()
                        raw = response.content
                    received = datetime.now(UTC)
                    source = retain_raw_response(
                        settings,
                        FEED_ID,
                        raw,
                        dict(
                            provider="tencent",
                            url=URL,
                            request=params,
                            collection_started_at=began.isoformat(),
                            retrieved_at=received.isoformat(),
                            parser_version="tencent-breadth-3",
                            audit_fields=list(AUDIT_FIELDS),
                            source_business_date="not_provided",
                            scope="response_aStock_sh_sz_bj",
                        ),
                    )
                    pages.append(source)
                    write_json(evidence_path, dict(state="collecting", pages=pages))
                    payload = json.loads(raw)
                    if type(payload.get("code")) is not int or payload["code"] != 0:
                        raise ValueError("TENCENT_INVALID_RESPONSE：榜单返回失败")
                    data = payload["data"]
                    if (
                        type(data["total"]) is not int
                        or type(data["offset"]) is not int
                    ):
                        raise ValueError("TENCENT_INVALID_COUNT：总数和偏移须为整数")
                    page = data["rank_list"]
                    current_total = int(data["total"])
                    if total is None:
                        total = current_total
                    if (
                        total <= 0
                        or total > 20000
                        or current_total != total
                        or int(data["offset"]) != offset
                    ):
                        raise ValueError("TENCENT_MOVING_PAGES：总数或页边界发生变化")
                    if len(page) != min(count, total - offset):
                        raise ValueError("TENCENT_MISSING_PAGE：榜单页不完整")
                    if any(not AUDIT_FIELDS.keys() <= item.keys() for item in page):
                        raise ValueError("TENCENT_MISSING_FIELD：榜单缺少统计必需字段")
                    codes = [item["code"] for item in page]
                    if (
                        len(set(codes)) != len(codes)
                        or previous
                        and codes[:overlap] != previous[-overlap:]
                    ):
                        raise ValueError("TENCENT_MOVING_PAGES：重叠页成员或顺序不一致")
                    for item in page:
                        key = item["code"]
                        if key not in seen:
                            seen[key] = item
                            continue
                        difference = snapshot_difference(
                            seen[key], item, required_fields=AUDIT_FIELDS
                        )
                        if difference is None:
                            continue
                        difference.update(code=key, offset=offset)
                        if difference["conflicting_fields"]:
                            write_json(
                                evidence_path.parent / "conflict.json", difference
                            )
                            raise ValueError(
                                "TENCENT_DUPLICATE_CONFLICT：重叠记录的统计字段发生变化"
                            )
                        observations.append(difference)
                    previous = codes
                    if offset + len(page) == total:
                        break
                    offset += count - overlap
            if len(seen) != total:
                raise ValueError("TENCENT_INCOMPLETE_COVERAGE：去重总数不符")
            if received.astimezone(ZoneInfo("Asia/Shanghai")).date() != session:
                raise ValueError(
                    "TENCENT_CROSSED_SESSION：采集跨越本地日期，禁止发布当日统计"
                )
            check_feed_access(settings, FEED_ID, "acquire")
            audit_path = evidence_path.parent / "audit.json"
            write_json(
                audit_path,
                {
                    "session_date": session_date,
                    "collection_started_at": began.isoformat(),
                    "collection_finished_at": received.isoformat(),
                    "audit_fields": list(AUDIT_FIELDS),
                    "non_statistical_changes": observations,
                    "pages": len(pages),
                    "unique_records": len(seen),
                },
            )
            audit_ref = {
                "provider": "tencent",
                "session_date": session_date,
                "collection_started_at": began.isoformat(),
                "collection_finished_at": received.isoformat(),
                "audit_fields": list(AUDIT_FIELDS),
                "non_statistical_changes": len(observations),
                "evidence_path": str(audit_path.relative_to(settings.storage_root)),
                "sha256": sha256_file(audit_path),
            }
            result = merge_feed(
                settings,
                FEED_ID,
                normalize_snapshot(list(seen.values()), began, received),
                get_feed(FEED_ID, settings).contract(),
                source_refs=[*pages, audit_ref],
                eligibility="exploration",
            )
            write_json(
                evidence_path,
                dict(
                    state="published",
                    pages=pages,
                    total=total,
                    revision=result["revision"],
                ),
            )
            store.record_run_success(run_id, result["revision"])
            return {
                **result,
                "requests": len(pages),
                "bytes": sum(page["bytes"] for page in pages),
                "source_business_date": "not_provided",
            }
        except Exception as error:
            write_json(
                evidence_path,
                dict(
                    state="failed",
                    pages=pages,
                    non_statistical_changes=observations,
                    error_type=type(error).__name__,
                    reason=str(error),
                ),
            )
            store.record_run_failure(
                run_id,
                getattr(error, "code", "SNAPSHOT_REJECTED"),
                str(error),
                evidence_path=str(evidence_path.relative_to(settings.storage_root)),
                next_retry_at=None,
            )
            raise
