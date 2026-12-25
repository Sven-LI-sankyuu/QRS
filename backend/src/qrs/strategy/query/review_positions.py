"""按同一组实际快照计算选线、可绘制的仓位与指定时点的明细，不展开候选池矩阵。"""

from collections import defaultdict
from math import isfinite

import pandas as pd

# 限制色带矩阵和随图提供的非零仓位。超出预算的明细按单个时点取。
MAX_CELLS = 100_000
MAX_BANDS = 500


def project_positions(
    rows, *, mode="auto", at=None, search="", start=None, end=None, focus=None
):
    """先算完整分母和固定名单，再按方向汇总。缺测不加入平均值分母。"""
    if mode not in {"auto", "full", "summary"}:
        raise ValueError("未知的仓位绘制方式")
    rows = [
        row
        for row in rows
        if (not start or row["date"] >= start) and (not end or row["date"] <= end)
    ]
    if at:
        selected = next(
            (r for r in rows if pd.Timestamp(r["at"]) == pd.Timestamp(at)), None
        )
        if not selected or not selected["complete"]:
            return {"detail": [], "reason": "该时点没有完整实仓快照"}
        detail = [
            w
            for w in selected["weights"]
            if search.casefold() in w["symbol"].casefold()
        ]
        return {
            "detail": sorted(detail, key=lambda w: (-abs(w["weight"]), w["symbol"]))
        }
    totals = defaultdict(float)
    nonzero = 0
    valid = 0
    latest = {}
    for row in rows:
        if not row["complete"]:
            continue
        valid += 1
        latest = {}
        for w in row["weights"]:
            symbol, value = w["symbol"], abs(w["weight"])
            if symbol in latest or not isfinite(value):
                raise ValueError("实仓标的重复或权重无效")
            latest[symbol] = value
            if value:
                totals[symbol] += value
                nonzero += 1
    ranked = sorted(totals, key=lambda s: (-totals[s], s))
    count = len(ranked)
    blocked = count * len(rows) > MAX_CELLS or count > MAX_BANDS
    if blocked and mode == "full":
        raise ValueError("完整仓位超过绘制预算，请使用汇总、定位标的或缩短区间")
    summary = mode == "summary" or (mode == "auto" and (count > 30 or blocked))
    keep = set(ranked[:15] if summary else ranked)
    if focus in totals:
        keep.add(focus)
    if (len(keep) + 2) * len(rows) > 500_000:
        raise ValueError("仓位时间点过多，请缩短统计区间")
    include_flat = not summary and sum(len(row["weights"]) for row in rows) <= MAX_CELLS
    # 汇总色带可以包含少量实际持仓。保留成员归属，表格可直接按同一颜色列出证券。
    show_members = summary and nonzero <= MAX_CELLS
    output = []
    for row in rows:
        visible = []
        long = short = other_long = other_short = 0.0
        members = {True: [], False: []}
        active = 0
        for w in row["weights"] if row["complete"] else []:
            value = w["weight"]
            if not value:
                if include_flat:
                    visible.append(w)
                continue
            active += 1
            long += max(0, value)
            short += min(0, value)
            if w["symbol"] in keep:
                visible.append(w)
            else:
                if show_members:
                    members[value > 0].append(w)
                other_long += max(0, value)
                other_short += min(0, value)
        for symbol, value in (("其他多头", other_long), ("其他空头", other_short)):
            if value:
                band = dict(
                    symbol=symbol,
                    weight=value,
                    group_side="long" if value > 0 else "short",
                )
                if show_members:
                    band["members"] = members[value > 0]
                visible.append(band)
        output.append(
            {**row, "weights": visible, "long": long, "short": short, "count": active}
        )
    return dict(
        rows=output,
        held=count,
        grouped=summary,
        blocked=blocked,
        average=[dict(symbol=s, weight=totals[s] / valid) for s in ranked[:5]],
        latest=sorted((s for s in latest if latest[s]), key=lambda s: (-latest[s], s))[
            :5
        ],
        latest_at=next((r["at"] for r in reversed(rows) if r["complete"]), None),
    )
