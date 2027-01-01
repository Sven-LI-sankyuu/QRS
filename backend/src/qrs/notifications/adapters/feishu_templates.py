"""按中立事件渲染四类标准飞书卡片，只发送公开字段。"""

import json
import re
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from zoneinfo import ZoneInfo

from qrs.preferences import MarketColorConvention

from ..contracts import NotificationEvent
from .feishu_format import DISPLAY_TIMEZONE, beijing, display, fault_reason, visible


def markdown(text: str) -> dict:
    """创建标准富文本节点。"""
    return dict(tag="markdown", content=text)


def metric_column(
    row: dict,
    *,
    market_color_convention: MarketColorConvention = "green_up",
    financial: bool = False,
) -> dict:
    """核心数字以灰标签和粗体组成一列，仅金融涨跌值按偏好着色。"""
    value = display(row.get("value"), row.get("unit") or "", row.get("signed", False))
    rendered = visible(value)
    number = re.fullmatch(
        r"([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s*%|\s+[A-Z]{3})?",
        value,
    )
    raw = row.get("value")
    change = (
        raw
        if isinstance(raw, (int, float)) and not isinstance(raw, bool)
        else float(number[1].replace(",", ""))
        if number
        else None
    )
    if financial and change is not None and change != 0:
        up, down = (
            ("green", "red")
            if market_color_convention == "green_up"
            else ("red", "green")
        )
        rendered = f"<font color='{up if change > 0 else down}'>{rendered}</font>"
    text = f"<font color='grey'>{visible(row['label'])}</font>\n**{rendered}**"
    return dict(tag="column", width="weighted", weight=1, elements=[markdown(text)])


def encoded_size(value: dict) -> int:
    """按实际请求体计算UTF-8字节，禁止非有限数值。"""
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())


def table_cell(label: str, value: object, *, market_watch: bool) -> str:
    """仅调整飞书看盘表的收盘报价，保留原单位和非数字占位。"""
    text = str(value)
    if market_watch and label == "收盘":
        price, space, unit = text.partition(" ")
        if re.fullmatch(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", price):
            close = Decimal(price.replace(",", ""))
            text = f"{close:,.2f}{space}{unit}"
    return visible(text)


def chart_spec(chart: dict, *, market_watch: bool = False) -> dict:
    """渠道内转换图表，横轴显示北京时间并保留真实时间间隔及参考线。"""
    if chart["kind"] == "pie":
        return dict(
            type="pie",
            data=dict(
                values=[
                    dict(label=visible(row["label"]), value=float(row["value"]))
                    for row in chart["values"]
                ]
            ),
            valueField="value",
            categoryField="label",
        )
    if chart["kind"] != "line":
        raise ValueError("未知通知图表类型")
    points = [
        dict(
            time=int(
                (
                    datetime.fromisoformat(row["at"]).timestamp()
                    + datetime.fromisoformat(row["at"])
                    .astimezone(ZoneInfo(DISPLAY_TIMEZONE.get()))
                    .utcoffset()
                    .total_seconds()
                )
                * 1000
            ),
            value=round(row["value"], 2)
            if market_watch and row["value"] is not None
            else row["value"],
        )
        for row in chart["points"]
    ]
    levels = list(chart.get("reference_lines", []))
    if chart.get("baseline") is not None:
        levels.append(dict(value=chart["baseline"], label=""))
    values = [row["value"] for row in points + levels if row["value"] is not None]
    low, high = min(values), max(values)
    pad = max((high - low) * 0.12, 0.01)
    label = f"{chart['title']}（{chart['unit']}，{DISPLAY_TIMEZONE.get()}）"
    spec = dict(
        type="line",
        title=dict(text=visible(label)),
        data=dict(values=points),
        xField="time",
        yField="value",
        invalidType="break",
        axes=[
            dict(
                type="time",
                orient="bottom",
                layers=[
                    dict(timeFormat="%m-%d %H:%M", timeFormatMode="utc", tickCount=3)
                ],
            ),
            dict(
                type="linear", orient="left", zero=False, min=low - pad, max=high + pad
            ),
        ],
        markLine=[
            dict(
                y=row["value"],
                endSymbol=dict(visible=False),
                label=dict(
                    visible=bool(row["label"]),
                    text=visible(row["label"]),
                    position=("insideStartTop", "insideStartBottom")[index % 2],
                ),
                line=dict(style=dict(lineDash=[4, 4])),
            )
            for index, row in enumerate(levels)
        ],
    )
    if market_watch:
        # 图点保留数值类型，刻度和悬停提示另行补齐末尾的零。
        spec["axes"][1]["label"] = dict(formatter=",.2f")
        spec["formatter"] = dict(timeMode="utc")
        tooltip = dict(
            title=dict(valueFormatter="{time:%m-%d %H:%M}"),
            content=[dict(key="收盘", valueFormatter="{value:,.2f}")],
        )
        spec["tooltip"] = dict(mark=tooltip, dimension=tooltip)
    return spec


def order_content(
    event: NotificationEvent, name: str
) -> tuple[str, str, str, list[dict]]:
    """从委托上下文读取动作和四格事实，兼容缺少上下文的历史成交。"""
    metadata = event.payload.metadata
    order = metadata.get("order", {})
    context = order.get("order_context", {})
    instrument = context.get("instrument") or metadata.get("instrument") or order
    intent = context.get("intent", {})
    outcome = context.get("outcome")
    if outcome is None and (order.get("risk") or {}).get("accepted") is False:
        outcome = "risk_rejected"
    filled = order.get("kind") == "execution" or outcome == "execution"
    action = (
        "成交确认"
        if filled
        else {
            "risk_rejected": "风控拒单",
            "switch_off": "下单受限",
            "disarmed": "下单受限",
            "not_sent": "委托未发送",
            "submitted": "委托提交",
            "cancelled": "委托撤销",
        }.get(
            outcome,
            "委托提交" if order.get("kind") == "order_submitted" else "交易计划",
        )
    )
    symbol = (
        order.get("symbol")
        or instrument.get("symbol")
        or order.get("instrument_id")
        or "标的待核对"
    )
    side = {"buy": "买入", "sell": "卖出", "BOT": "买入", "SLD": "卖出"}.get(
        intent.get("side") or order.get("side"), "方向待核对"
    )
    price = (
        order.get("price")
        if filled
        else intent.get("limit_price") or intent.get("stop_price")
    )
    quantity = order.get("quantity") if filled else intent.get("quantity")
    currency = (
        instrument.get("currency")
        or order.get("currency")
        or context.get("before", {}).get("currency")
        or ""
    )
    multiplier = instrument.get(
        "multiplier", 1 if instrument.get("sec_type") == "STK" else None
    )
    amount = order.get("notional")
    amount = (
        amount
        if amount is not None
        else (
            quantity * price * multiplier
            if None not in (quantity, price, multiplier)
            else None
        )
    )
    unit = (
        "手"
        if instrument.get("sec_type") == "FUT"
        else "股"
        if instrument.get("sec_type") == "STK"
        else "单位"
    )
    before, after = (
        context.get("before", {}).get("quantity"),
        context.get("after", {}).get("quantity"),
    )
    position = (
        f"{before} → {after} {unit}"
        if before is not None and after is not None
        else "未记录"
    )
    amount_currency = order.get("notional_currency") or currency
    quantity_display = order.get("quantity_text", quantity) if filled else quantity
    price_display = order.get("price_text", price) if filled else price
    summary = event.payload.summary
    if filled and quantity is not None and price is not None:
        summary = (
            f"{side} {display(quantity_display)} {unit} {symbol} "
            f"@ {display(price_display, currency)}，"
            f"名义金额 {display(amount, amount_currency)}。"
        )
    if metadata.get("sync_delay_minutes"):
        summary += f"延迟同步 {metadata['sync_delay_minutes']:g} 分钟。"
    metrics = [
        dict(label="标的与方向", value=f"{symbol} · {side}"),
        dict(
            label="成交价与金额" if filled else "委托价与金额",
            value=(
                f"{display(price_display, currency)} / "
                f"{display(amount, amount_currency)}"
            ),
        ),
        dict(label="持仓变化", value=position),
        dict(
            label="成交日期"
            if metadata.get("time_precision") == "date"
            else "成交时间"
            if filled
            else "委托时间",
            value=metadata["fact"]["trade_date"] + "（日内时刻未提供）"
            if metadata.get("time_precision") == "date"
            else beijing(
                metadata.get("broker_at") or order.get("broker_at") or event.created_at
            ),
        ),
    ]
    return action, "green" if filled else "orange", summary, metrics


def account_content(event: NotificationEvent) -> tuple[str, str, str, list[dict]]:
    """独立账户从已提交的逐笔和事故渲染。保留原事件身份及费用精度。"""
    data = event.payload.metadata
    source = {"ibkr": "盈透", "alpaca": "Alpaca", "paper_sim": "本地撮合"}[
        data["broker"]
    ]
    env = {"paper": "模拟", "live": "实盘"}[event.environment]
    name = f"{source}（{env}）"
    summary = visible(event.payload.summary)
    subtype = data["subtype"]
    if event.category == "health_alert":
        action = "账户风险反复" if subtype == "flapping" else event.title
        recovered = subtype == "recovery"
        return (
            visible(f"[{action}] {name}"),
            "green" if recovered else "red",
            summary,
            [
                dict(label="首次发现", value=beijing(data["started_at"])),
                dict(
                    label="账户值守人复核",
                    value="最新控制状态" if recovered else "原票、持仓和处置权限",
                ),
            ],
        )
    if event.category != "order" or subtype not in {"fill", "fee"}:
        raise ValueError("独立账户通知类型无效")
    quantity = data["quantity"]
    price = Decimal(data["price"])
    fee = Decimal(data["fee"]) if data["fee"] is not None else None
    if (
        type(quantity) is not int
        or not quantity
        or not price.is_finite()
        or price <= 0
        or (fee is not None and not fee.is_finite())
        or (subtype == "fee" and fee is None)
    ):
        raise ValueError("成交量价或费用依据不完整")
    side = "买入" if quantity > 0 else "卖出"
    action = "成交确认" if subtype == "fill" else "费用确认"
    return (
        visible(f"[{action}] {data['symbol']} · {name}"),
        "green" if subtype == "fill" else "blue",
        summary,
        [
            dict(label="方向与数量", value=f"{side} {abs(quantity):,} 股"),
            dict(label="成交价", value=display(price, "USD")),
            dict(
                label="逐笔费用",
                value=display(fee, "USD") if fee is not None else "费用待核",
            ),
            dict(label="成交时间", value=beijing(data["execution_at"])),
        ],
    )


def content(event: NotificationEvent) -> tuple[str, str, str, list[dict]]:
    """按四类事实生成完整标题及核心指标，下单权限始终使用来源事实。"""
    payload, metadata = event.payload, event.payload.metadata
    # 原部署的报表成交也带账户责任标记，继续按原有委托和币种上下文展示。
    if (
        metadata.get("account_responsibility")
        and {"broker", "release", "sequence"} <= metadata.keys()
    ):
        return account_content(event)
    subtype = metadata.get("subtype")
    names = ("deployment_short_name", "deployment_name", "market_name", "display_name")
    name = visible(next((metadata[key] for key in names if metadata.get(key)), "平台"))
    env = dict(paper="模拟", live="实盘", platform="平台")[event.environment]
    color = dict(error="red", warning="orange", info="blue")[event.severity]
    summary, metrics = payload.summary, list(payload.metrics)
    action = event.title
    if event.category == "health_alert":
        gate = dict(
            armed="已授权，仍受风控检查", disarmed="下单关闭", blocked="下单受限"
        ).get(metadata.get("execution_gate"), "下单权限待核实")
        details_name = (
            "数据页"
            if metadata.get("pipeline_id")
            else "概览页"
            if event.environment == "platform"
            else "部署详情"
        )
        reason, suggestion = fault_reason(
            metadata.get("root_cause") or summary, details_name=details_name
        )
        impact = (
            gate
            if event.environment == "live"
            else "模拟观察受影响；" + gate
            if event.environment == "paper"
            else "数据更新受影响"
            if metadata.get("pipeline_id")
            else "平台共享服务受影响"
        )
        if subtype == "recovery":
            action, color = "已恢复", "green"
            summary = (
                f"{name}已稳定恢复，当前{gate}。"
                if event.environment != "platform"
                else f"{name}已稳定恢复。"
            )
            suggestion = "无需操作，继续观察"
        elif subtype == "flapping":
            action = "震荡熔断"
            summary = f"{reason}。短时反复故障，后续变化合并记录。{suggestion}。"
        else:
            action = (
                "数据异常"
                if metadata.get("pipeline_id")
                else "实盘故障"
                if event.environment == "live"
                else "运行故障"
            )
            summary = f"{reason}。{suggestion}。"
        if metadata.get("automatic_retry") is True and subtype != "recovery":
            summary += "系统正在自动重试。"
        duration = metadata.get("duration_seconds")
        time_value = (
            f"{duration / 60:.1f} 分钟"
            if duration is not None and subtype in {"recovery", "flapping"}
            else beijing(metadata.get("started_at") or event.created_at)
        )
        if subtype in {"recovery", "flapping"}:
            time_value += f"；累计故障 {metadata.get('failure_count', 1)} 次"
        metrics = [
            dict(label=key, value=value)
            for key, value in [
                ("影响对象", name),
                (
                    "交易影响 / 下单门禁",
                    impact
                    if subtype != "recovery"
                    else gate
                    if event.environment != "platform"
                    else "服务已恢复",
                ),
                ("建议动作", suggestion),
                (
                    "累计持续时长"
                    if subtype in {"recovery", "flapping"}
                    else "开始时间",
                    time_value,
                ),
            ]
        ]
    elif event.category == "order" and subtype == "fee":
        action, color = "费用确认", "blue"
    elif event.category == "order":
        action, color, summary, metrics = order_content(event, name)
        order = metadata.get("order", {})
        symbol = order.get("symbol") or order.get("order_context", {}).get(
            "instrument", {}
        ).get("symbol")
        if symbol:
            name = f"{symbol} · {name}"
    elif event.category == "periodic_report":
        action = "盘前就绪" if subtype == "premarket" else "收盘快报"
        if subtype == "premarket" and event.severity != "info":
            action, color = "盘前待检查", "orange"
        metrics = [
            row for row in metrics if row.get("value") != "券商未提供独立可用现金"
        ]
        if subtype == "premarket":
            metrics = [
                {
                    **row,
                    "label": "下单权限" if row["label"] == "下单开关" else row["label"],
                }
                for row in metrics
            ]
            if not any(row["label"] == "检查结论" for row in metrics):
                metrics.append(
                    dict(
                        label="检查结论",
                        value="已就绪" if event.severity == "info" else "待检查",
                    )
                )
    elif event.category == "market_watch":
        action = "每日看盘"
        name += " · " + metadata.get("session_date", "日期待核对")[-5:]
        metrics = [
            row
            for row in metrics
            if row.get("label")
            not in {"正式来源版本", "比较的前一交易日", "所属交易日"}
        ]
        if not metrics:
            for table in payload.tables:
                columns = table["columns"]
                field = next(
                    (col for col in ("日涨跌", "价格涨跌") if col in columns), None
                )
                if field:
                    index = columns.index(field)
                    metrics = [
                        dict(label=row[0], value=row[index])
                        for row in table["rows"][:4]
                    ]
                    break
    if metadata.get("test"):
        action = "测试·" + action
    suffix = (
        f"（{env}）"
        if event.environment != "platform" and event.category != "health_alert"
        else ""
    )
    return (
        visible(f"[{action}] {name}{suffix}"),
        color,
        visible(summary)[:1500],
        metrics[:6],
    )


def _render_pages(
    event: NotificationEvent,
    *,
    market_color_convention: MarketColorConvention = "green_up",
) -> list[dict]:
    """单卡最多五行明细，超长非核心内容明确收缩，完整事实保留网页链接。"""
    title, color, summary, metrics = content(event)
    elements = [markdown(summary)]
    for offset in range(0, len(metrics), 2):
        elements.append(
            dict(
                tag="column_set",
                flex_mode="none",
                columns=[
                    metric_column(
                        row,
                        market_color_convention=market_color_convention,
                        financial=event.category == "market_watch"
                        or (
                            event.category == "periodic_report"
                            and event.payload.metadata.get("subtype") != "premarket"
                            and row["label"]
                            in {
                                "今日净资产变化",
                                "累计收益率",
                                "净资产增减",
                                "累计损益",
                            }
                        ),
                    )
                    for row in metrics[offset : offset + 2]
                ],
            )
        )
    reports = event.category in {"market_watch", "periodic_report"}
    market_watch = event.category == "market_watch"
    for table in event.payload.tables[:1] if reports else []:
        columns, rows = (table["columns"], table["rows"])
        if any(len(row) != len(columns) for row in rows):
            raise ValueError("通知表格行列数量不一致")
        elements.append(
            dict(
                tag="table",
                page_size=5,
                columns=[
                    dict(
                        name=f"c{i}",
                        display_name=visible(label),
                        data_type="text",
                        horizontal_align="left" if i == 0 else "right",
                    )
                    for i, label in enumerate(columns)
                ],
                rows=[
                    {
                        f"c{i}": table_cell(
                            columns[i], value, market_watch=market_watch
                        )
                        for i, value in enumerate(row)
                    }
                    for row in rows[:5]
                ],
            )
        )
    elements.extend(
        dict(tag="chart", chart_spec=chart_spec(chart, market_watch=market_watch))
        for chart in event.payload.charts[:1]
        if reports
    )
    footer = markdown(
        f"<font color='grey'>{beijing(event.created_at)} · "
        f"{sha256(event.event_id.encode()).hexdigest()[:12]}</font>"
    )
    button_text = (
        "查看看盘"
        if event.category == "market_watch"
        else "查看数据"
        if event.payload.metadata.get("pipeline_id")
        else "查看概览"
        if event.environment == "platform"
        else "查看部署详情"
    )
    button = (
        dict(
            tag="button",
            text=dict(tag="plain_text", content=button_text),
            behaviors=[dict(type="open_url", default_url=event.details_url)],
        )
        if event.details_url
        and re.fullmatch(
            r"https?://[A-Za-z0-9.-]+(?::[0-9]+)?/(?:data|deployments/[A-Za-z0-9_.-]+|market-watch\?market=[a-z_]+)?",
            event.details_url,
        )
        else None
    )
    coverage = (
        sum(len(table["rows"]) for table in event.payload.tables) > 5
        or len(event.payload.tables) > 1
        or len(event.payload.charts) > 1
    )
    if coverage:
        elements.append(markdown("卡片展示部分明细，完整内容请打开详情。"))
    body = [*elements, *([button] if button else []), footer]
    message = dict(
        msg_type="interactive",
        card=dict(
            schema="2.0",
            header=dict(template=color, title=dict(tag="plain_text", content=title)),
            body=dict(elements=body),
        ),
    )
    removable = [item for item in body if item["tag"] in {"chart", "table"}]
    while encoded_size(message) > 19400:
        if not removable or not button:
            raise ValueError("核心通知内容超过单卡容量")
        body.remove(removable.pop())
        if not coverage:
            body.insert(1, markdown("部分明细超过单卡容量，完整内容请打开详情。"))
            coverage = True
    return [message]


def render_pages(
    event: NotificationEvent,
    *,
    market_color_convention: MarketColorConvention = "green_up",
) -> list[dict]:
    """使用事件冻结的工作区时区，线程间展示上下文保持隔离。"""
    zone = event.payload.metadata.get("display_timezone", "Asia/Shanghai")
    ZoneInfo(zone)
    token = DISPLAY_TIMEZONE.set(zone)
    try:
        return _render_pages(event, market_color_convention=market_color_convention)
    finally:
        DISPLAY_TIMEZONE.reset(token)
