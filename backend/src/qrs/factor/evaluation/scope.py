"""按决策日和证券对齐研究成员，给逐期与批量评价提供相同的分母。"""

import pandas as pd


def with_membership(grid, frames):
    """固定范围保留全网格。动态范围要求逐格明确给出成员资格和停牌事实。"""
    fields = ["in_comparison", "suspended"]
    if not any("in_comparison" in f for f in frames.values()):
        return grid.assign(_member=True, _eligible=True)
    records = []
    for symbol, frame in frames.items():
        if not set(fields) <= set(frame) or any(
            not pd.api.types.is_bool_dtype(frame[k]) or frame[k].isna().any()
            for k in fields
        ):
            raise ValueError("动态成员与停牌状态须逐格明确")
        if (frame.suspended & ~frame.in_comparison).any():
            raise ValueError("停牌记录不属于当日比较范围")
        records.append(
            pd.DataFrame(
                {
                    "_session": pd.to_datetime(frame.date, utc=True),
                    "instrument_id": frame.instrument_id
                    if "instrument_id" in frame
                    else symbol,
                    "_member": frame.in_comparison,
                    "_eligible": frame.in_comparison & ~frame.suspended,
                }
            )
        )
    aligned = (
        grid.assign(_session=pd.to_datetime(grid.date, utc=True))
        .merge(
            pd.concat(records, ignore_index=True),
            on=["_session", "instrument_id"],
            how="left",
            validate="one_to_one",
        )
        .drop(columns="_session")
    )
    if aligned._eligible.isna().any():
        raise ValueError("评价日缺少成员或停牌证据")
    return aligned
