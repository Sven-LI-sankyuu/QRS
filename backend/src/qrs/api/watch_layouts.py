"""本机看盘配置读写和预览查询。静态路由先于收盘看板的市场参数注册。"""

from typing import Literal

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request

from qrs.api.access import public_readonly
from qrs.contracts import StrictModel
from qrs.data.query.watch_layouts import (
    Active,
    Conflict,
    Id,
    Layout,
    Layouts,
    Watchlist,
)
from qrs.data.query.watch_previews import Preview, read_preview, revisions
from qrs.data.sources.watch_symbols import WatchQuote


def local(request: Request):
    """请求入口二次校验，禁止非 JSON 写入。"""
    if public_readonly(request):
        raise HTTPException(403, "local_only")
    if (
        request.method == "POST"
        and request.headers.get("content-type", "").split(";")[0] != "application/json"
    ):
        raise HTTPException(415, "json_required")
    try:
        yield Layouts(request.app.state.settings)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "missing") from None
    except (ValueError, OSError, yaml.YAMLError):
        raise HTTPException(422, "invalid_config") from None


local_store = Depends(local)
router = APIRouter(prefix="/api/market-watch")


class Summary(StrictModel):
    """损坏的布局没有可写版本。"""

    layout_id: str
    name: str
    version: str | None


class Saved(StrictModel):
    """保存回执。"""

    layout: Layout
    version: str


class Snapshot(StrictModel):
    """跟随页仅加载目标声明和结果的指纹。"""

    layouts: list[Summary]
    active: Active
    selected: Saved | None
    revisions: dict[str, str]
    problem: Literal["missing", "invalid"] | None


class Save(StrictModel):
    """创建时版本为空。"""

    layout: Layout
    version: str | None
    activate: bool = False


class Favorites(StrictModel):
    """自选有独立写入版本。"""

    watchlist: Watchlist
    version: str | None


class Switch(StrictModel):
    """空标识解除激活。"""

    layout_id: Id | None


class Delete(StrictModel):
    """只删除指定版本。"""

    layout_id: Id
    version: str


class Result(StrictModel):
    """计算中或失败时仍可保留已核对的历史值。"""

    state: Literal["pending", "ready", "running", "stale", "failed"]
    preview: Preview | None


@router.get("/layouts")
def layouts(layout: Id | None = None, store: Layouts = local_store) -> Snapshot:
    """无参数跟随激活状态，指定布局时不修改激活文件。"""
    items = store.index()
    active = store.active()
    key = layout or active.layout_id
    chosen = None
    stamps = {}
    problem = None
    if key:
        try:
            item, version = store.show(key)
            chosen = Saved(layout=item, version=version)
            stamps = revisions(store, item)
        except FileNotFoundError:
            problem = "missing"
        except (ValueError, OSError, yaml.YAMLError):
            problem = "invalid"
    return Snapshot(
        layouts=items, active=active, selected=chosen, revisions=stamps, problem=problem
    )


@router.post("/layouts")
def save(body: Save, store: Layouts = local_store) -> Saved:
    """显式保存，按需同步激活。"""
    layout, version = store.save(body.layout, body.version, body.activate)
    return Saved(layout=layout, version=version)


@router.post("/activate")
def activate(body: Switch, store: Layouts = local_store) -> Active:
    """切换全局激活项。"""
    return store.activate(body.layout_id)


@router.post("/delete")
def delete(body: Delete, store: Layouts = local_store) -> dict[str, bool]:
    """拒绝删除激活中的布局。"""
    store.delete(body.layout_id, body.version)
    return {"deleted": True}


@router.get("/watchlist")
def watchlist(store: Layouts = local_store) -> Favorites:
    """共享列表不随布局切换。"""
    item, version = store.watchlist()
    return Favorites(watchlist=item, version=version)


@router.post("/watchlist")
def update(body: Favorites, store: Layouts = local_store) -> Favorites:
    """只在显式编辑时落盘。"""
    item, version = store.save(body.watchlist, body.version)
    return Favorites(watchlist=item, version=version)


@router.get("/previews")
def preview(layout: Id, pane: Id, layer: Id, store: Layouts = local_store) -> Result:
    """按稳定身份读取一个图层。"""
    return Result(**read_preview(store, layout, pane, layer))


class Pulse(StrictModel):
    """首页仅需前六个自选身份与可用快照。"""

    keys: list[str]
    quotes: list[WatchQuote]


@router.get("/pulse")
async def pulse(request: Request, store: Layouts = local_store) -> Pulse:
    """本机只读入口，不初始化布局或请求上游。"""
    watchlist, _ = store.watchlist()
    keys = [k for group in watchlist.groups for k in group.keys][:6]
    return Pulse(keys=keys, quotes=request.app.state.terminal.snapshots(keys))
