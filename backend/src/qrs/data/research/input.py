"""校验精确数据版本并准备单一研究输入，市场语义由冻结清单确定。"""

from qrs.data.assets.feed_evidence import feed_manifest, read_operation
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feeds import DataFeedDefinition
from qrs.data.assets.index import ReadonlyDataIndex


def research_calendar(name, start, end):
    """覆盖请求边界两侧的完整会话，允许研究区间在休市日开始或结束。"""
    import exchange_calendars as xcals
    import pandas as pd

    return xcals.get_calendar(
        name,
        start=pd.Timestamp(start) - pd.Timedelta(days=7),
        end=pd.Timestamp(end) + pd.Timedelta(days=7),
    )


@read_operation
def frozen_feed_contract(
    settings,
    reference,
    *,
    require_research=True,
    symbols=None,
    start=None,
    end_exclusive=None,
):
    """核对不可变清单摘要，读取当时发布的合同，拒绝用当前目录补历史。"""
    identity, revision = reference.split("@")
    row = feed_version(ReadonlyDataIndex(settings), identity, revision)
    manifest = feed_manifest(row)
    if row["audit_state"] != "passed":
        raise ValueError("研究输入要求审计通过且具有 research 资格")
    from qrs.data.assets.access import check_feed_access

    check_feed_access(
        settings,
        identity,
        "read",
        manifest=manifest,
        symbols=manifest["symbols"]
        if require_research and symbols is None
        else symbols,
        dependencies=require_research,
    )
    if require_research:
        check_feed_access(
            settings,
            identity,
            "derive",
            manifest=manifest,
            symbols=manifest["symbols"] if symbols is None else symbols,
        )
        if (
            row["eligibility"] != "research"
            or manifest.get("parent_revision")
            or symbols is not None
        ):
            if row["eligibility"] != "research" and (
                symbols is None or start is None or end_exclusive is None
            ):
                raise ValueError("研究输入要求 research 资格，混合版本须指定精确范围")
            from qrs.data.assets.feed_read import read_feed_frame

            read_feed_frame(
                ReadonlyDataIndex(settings),
                identity,
                revision,
                symbols=symbols or manifest["symbols"],
                start=start or manifest["start"],
                end_exclusive=end_exclusive or manifest["end_exclusive"],
                require_research=True,
                fixed_membership=False,
            )
    if "contract" not in manifest:
        raise ValueError("历史数据版本缺少冻结 contract，请显式迁移后研究")
    contract = DataFeedDefinition.model_validate(
        {**manifest["contract"], "name": identity}
    )
    if contract.feed_id != identity:
        raise ValueError("数据版本与冻结合同身份冲突")
    return contract, manifest


def research_request(data, request=None):
    """无辅助输入时建立固定范围的最小面板请求，显式请求保持原样。"""
    from qrs.data.research.pit_panel import PITPanelRequest

    if data.source_id != "data_feed":
        raise ValueError("新因子研究须引用标准 DataFeed，请先通过正式入口发布数据")
    return request or PITPanelRequest(
        price_feed=f"{data.feed_id or data.dataset_id}@{data.revision}",
        universe=data.universe_revision,
        symbols=None if data.universe_revision else data.symbols,
        start=str(data.start),
        end_exclusive=str(data.end_exclusive),
        availability_policy=data.availability_policy,
    )


@read_operation
def prepare_research_input(settings, data, request=None):
    """注册与执行共用校验，返回持有完整来源和决策网格的时点输入。"""
    from qrs.data.research.pit_panel import PITDataPanel

    request = research_request(data, request)
    _, manifest = frozen_feed_contract(
        settings, request.price_feed, require_research=False
    )
    if (
        str(data.start) < manifest["start"]
        or str(data.end_exclusive) > manifest["end_exclusive"]
    ):
        raise ValueError("研究区间超出冻结数据版本覆盖")
    panel = PITDataPanel(settings, request)
    actual = (
        request.price_feed,
        request.start,
        request.end_exclusive,
        set(panel.symbols),
        request.universe,
        request.availability_policy,
    )
    expected = (
        f"{data.feed_id or data.dataset_id}@{data.revision}",
        str(data.start),
        str(data.end_exclusive),
        set(data.symbols),
        data.universe_revision,
        data.availability_policy,
    )
    if actual != expected:
        raise ValueError("研究主行情与面板的身份、区间、范围或时间政策冲突")
    if (
        data.frequency != panel.frequency
        or data.price_adjustment != panel.contract.price_adjustment
    ):
        raise ValueError("研究声明的频率或价格口径与冻结数据合同冲突")
    if request.universe and data.survivorship_bias != "point_in_time":
        raise ValueError("历史成员范围须显式声明 point_in_time")
    if not request.universe and data.survivorship_bias not in {
        "fixed_scope",
        "current_constituents",
    }:
        raise ValueError("固定范围须区分固定研究选择与当前成分回看")
    _ = panel.prices
    return panel


def frame_contract(frames):
    """核对运行内视图采用同一冻结合同；离线纯函数样本须自行声明市场。"""
    contracts = [frame.attrs.get("research_contract") for frame in frames.values()]
    if any(item != contracts[0] for item in contracts):
        raise ValueError("尚未实现混合研究日历或合同")
    return contracts[0]
