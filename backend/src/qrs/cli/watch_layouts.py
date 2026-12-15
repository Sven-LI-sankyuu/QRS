"""本机命令行编辑看盘配置。读取版本由调用方原样交回，冲突不重试。"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import typer

from qrs.config import get_settings
from qrs.io import read_yaml


def execute(action: Callable):
    """统一输出操作凭据或可识别的失败原因。"""
    from qrs.data.query.watch_layouts import Conflict, Layouts

    try:
        result = action(Layouts(get_settings()))
    except Exception as exc:
        typer.echo(
            json.dumps(
                dict(
                    ok=False,
                    error="conflict"
                    if isinstance(exc, Conflict)
                    else type(exc).__name__,
                    reason=str(exc),
                ),
                ensure_ascii=False,
            )
        )
        raise typer.Exit(1) from None
    typer.echo(json.dumps({"ok": True, **result}, ensure_ascii=False))


def describe(store, key):
    """明确区分已保存和已激活，不推断浏览器状态。"""
    layout, version = store.show(key)
    return dict(
        layout=layout.model_dump(),
        version=version,
        active=store.active().layout_id == key,
        url=f"/market-watch?layout={key}",
    )


def edit(
    store, key, file, version, grid, slot, token, interval, add_layer, activate, name
):
    """完整声明或按原布局局部修改，未指定的格子原样保留。"""
    from qrs.data.query.watch_layouts import Conflict, Layout

    exists = store.path(key).exists()
    original, current = store.show(key) if exists else (None, None)
    if version != current:
        raise Conflict("version_conflict")
    if file:
        data = read_yaml(file)
        if data.setdefault("layout_id", key) != key:
            raise ValueError("layout_id")
    elif original:
        data = original.model_dump()
    else:
        data = dict(layout_id=key, name=key, grid=1, panes=[])
    if name is not None:
        data["name"] = name
    count = grid if grid is not None else data["grid"]
    if count not in (1, 2, 4) or not 1 <= slot <= count:
        raise ValueError("grid / slot")
    if grid is not None or not file:
        data["grid"] = count
        data["panes"] = data["panes"][:count]
        if data.get("active_slot", 1) > count:
            data["active_slot"] = 1
        for i in range(len(data["panes"]), count):
            default = ("spot:BTCUSDT", "spot:ETHUSDT", "yahoo:AAPL", "sh:600519")[i]
            data["panes"].append(
                dict(pane_id="p" + uuid4().hex, key=default, interval="1d")
            )
    pane = data["panes"][slot - 1]
    if token is not None:
        pane["key"] = token
    if interval is not None:
        pane["interval"] = interval
    for text in add_layer or []:
        match = re.fullmatch(
            r"(MA|EMA|BOLL|RSI|MACD|VOL)(?:\((\d+)\)|:(\d+))?", text.upper()
        )
        if not match:
            raise ValueError("expected EMA(20), MACD:9, ...")
        kind, a, b = match.groups()
        period = int(a or b or {"MACD": 9, "RSI": 14}.get(kind, 20))
        pane.setdefault("layers", []).append(
            dict(type="builtin", layer_id="l" + uuid4().hex, kind=kind, period=period)
        )
        if kind == "VOL":
            pane["volume"] = True
    store.save(Layout.model_validate(data), version, activate)
    return describe(store, key)


def groups(store):
    """读取预设或已保存的共享自选。"""
    item, version = store.watchlist()
    return dict(watchlist=item.model_dump(), version=version)


def change_group(store, token, group, version, remove):
    """检查分组和版本，添加已有代码时显式移动至目标组。"""
    from qrs.data.query.watch_layouts import Conflict, Watchlist

    item, current = store.watchlist()
    if current != version:
        raise Conflict("version_conflict")
    if not 1 <= group <= len(item.groups):
        raise ValueError("group")
    target = item.groups[group - 1].keys
    if remove:
        target.remove(token)
    elif token not in target:
        for row in item.groups:
            if token in row.keys:
                row.keys.remove(token)
        target.append(token)
    store.save(Watchlist.model_validate(item.model_dump()), version)
    return groups(store)


def register(app):
    """将声明编辑和受信计算挂入已有看盘命令组。"""
    layout = typer.Typer(
        help="命名布局，格号从 1 开始。新建省略 --version，更新传读取版本。"
    )
    watchlist = typer.Typer(
        help="共享自选。组号从 1 开始，预置列表首次保存省略 --version。"
    )
    app.add_typer(layout, name="layout")
    app.add_typer(watchlist, name="watchlist")

    @layout.command("list")
    def index():
        """列出配置版本与当前激活项。"""
        execute(lambda s: dict(layouts=s.index(), active=s.active().model_dump()))

    @layout.command("show")
    def show(layout_id: str):
        """显示完整配置。"""
        execute(lambda s: describe(s, layout_id))

    @layout.command("save")
    def save(
        layout_id: str,
        file: Path | None = None,
        version: str | None = None,
        grid: int | None = None,
        slot: int = 1,
        symbol: str | None = None,
        interval: str | None = None,
        add_layer: list[str] | None = None,
        activate: bool = False,
        name: str | None = None,
    ):
        """局部修改。--symbol spot:BTCUSDT --add-layer EMA:20 可重复加层。"""
        execute(
            lambda s: edit(
                s,
                layout_id,
                file,
                version,
                grid,
                slot,
                symbol,
                interval,
                add_layer,
                activate,
                name,
            )
        )

    @layout.command("activate")
    def activate(layout_id: str):
        """激活指定布局，跟随页可采用。"""
        execute(
            lambda s: dict(
                active=s.activate(layout_id).model_dump(),
                url=f"/market-watch?layout={layout_id}",
            )
        )

    @layout.command("deactivate")
    def deactivate():
        """解除激活。"""
        execute(lambda s: dict(active=s.activate(None).model_dump()))

    @layout.command("delete")
    def delete(layout_id: str, version: str = typer.Option(...)):
        """删除非激活布局。"""

        def operation(store):
            """仅返回已核实的删除目标。"""
            store.delete(layout_id, version)
            return dict(deleted=layout_id, version=version)

        execute(operation)

    @watchlist.command("list")
    def listing():
        """列出自选及版本。"""
        execute(groups)

    @watchlist.command("add")
    def add(symbol: str, group: int = 1, version: str | None = None):
        """加入指定组。"""
        execute(lambda s: change_group(s, symbol, group, version, False))

    @watchlist.command("remove")
    def remove(symbol: str, group: int = 1, version: str | None = None):
        """移除指定组中的标的。"""
        execute(lambda s: change_group(s, symbol, group, version, True))

    @app.command("render-indicator")
    def render(
        layout: str = typer.Option(...),
        indicator: str = typer.Option(...),
        slot: int = 1,
        params: str | None = None,
        version: str | None = None,
        layer_id: str | None = None,
        bars: Path | None = None,
        timeout: int = 30,
    ):
        """计算工作区公式。首次添加需 --version，--bars 可提供同身份离线行情 JSON。"""
        from qrs.cli.watch_render import render_indicator

        execute(
            lambda s: render_indicator(
                s, layout, slot, indicator, params, version, layer_id, bars, timeout
            )
        )
