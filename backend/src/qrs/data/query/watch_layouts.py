"""看盘布局与共享自选。配置内容决定版本，激活和预览单独保存在运行目录。"""

import hashlib
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import ConfigDict, Field, TypeAdapter, model_validator

from qrs.contracts import StrictModel
from qrs.data.sources.watch_symbols import symbol
from qrs.io import read_json, write_yaml
from qrs.storage.atomic import atomic_json, utc_now
from qrs.storage.locking import exclusive_lock

Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")]
Color = Annotated[str, Field(pattern=r"^#[a-fA-F0-9]{6}$")]
Parameter = Annotated[str, Field(pattern=r"^[\w .%+-]{1,64}$")] | int | float | bool
identifier = TypeAdapter(Id)
LOCAL = frozenset({"layouts", "watchlist", "activate", "delete", "previews", "pulse"})


class Conflict(ValueError):
    """配置版本或计算目标已变化。"""


class Declaration(StrictModel):
    """布局只接受声明数据，不解释字符串和脚本。"""

    model_config = ConfigDict(strict=True)


class Plot(Declaration):
    """选线、画法及颜色。信号只在非空且非零的位置标记。"""

    pane: Literal["price", "separate"] = "price"
    lines: dict[Id, Literal["line", "histogram", "step", "signal"]] = Field(
        default_factory=dict, max_length=8
    )
    palette: list[Color] = Field(default_factory=list, max_length=8)


class Appearance(Declaration):
    """图层身份与显示偏好。"""

    layer_id: Id
    visible: bool = True
    color: Color | None = None


class Builtin(Appearance):
    """调用看盘和复盘共用的有界公式。"""

    type: Literal["builtin"]
    kind: Literal["MA", "EMA", "BOLL", "RSI", "MACD", "VOL"]
    period: int = Field(ge=2, le=500)


class Indicator(Appearance):
    """工作区引用只含标识、标量参数和展示方式。"""

    type: Literal["workspace_indicator"]
    indicator_id: Id
    parameters: dict[Id, Parameter] = Field(default_factory=dict, max_length=32)
    plot_spec: Plot = Field(default_factory=Plot)


class Pane(Declaration):
    """单格视图。比例与副图顺序按图层身份保存。"""

    pane_id: Id
    key: str = Field(max_length=40)
    interval: str
    range: (
        Literal["1D", "5D", "1M", "3M", "6M", "YTD", "1Y", "5Y", "All"]
        | Annotated[int, Field(ge=0, le=3653)]
    ) = 0
    scale: Literal["linear", "log"] = "linear"
    volume: bool = True
    layers: list[Annotated[Builtin | Indicator, Field(discriminator="type")]] = Field(
        default_factory=list, max_length=8
    )
    pane_ratios: dict[Id, Annotated[float, Field(gt=0, le=100000)]] = Field(
        default_factory=dict
    )
    order: list[Id] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_pane(self):
        """拒绝不支持的周期、名称碰撞及悬空窗格。"""
        if self.interval not in symbol(self.key).intervals:
            raise ValueError("interval")
        ids = {layer.layer_id for layer in self.layers}
        builtin = [
            entry_layer
            for entry_layer in self.layers
            if isinstance(entry_layer, Builtin)
        ]
        if len(ids) != len(self.layers) or ids & {
            "price",
            "volume",
            "__proto__",
            "constructor",
        }:
            raise ValueError("layer_id")
        if len(
            {(entry_layer.kind, entry_layer.period) for entry_layer in builtin}
        ) != len(builtin):
            raise ValueError("duplicate_builtin")
        if not self.volume and any(
            entry_layer.kind == "VOL" for entry_layer in builtin
        ):
            raise ValueError("volume")
        panes = {"volume"} | ids
        if (
            set(self.order) - panes
            or len(set(self.order)) != len(self.order)
            or set(self.pane_ratios) - panes - {"price"}
        ):
            raise ValueError("pane_reference")
        return self


class Layout(Declaration):
    """布局与 CLI 操作均从第 1 格开始计数。"""

    schema_version: Literal[1] = 1
    layout_id: Id
    name: str = Field(min_length=1, max_length=80, pattern=r"\S")
    description: str = Field(default="", max_length=500)
    updated_at: str | None = None
    grid: Literal[1, 2, 4]
    active_slot: int = Field(default=1, ge=1)
    sync_crosshair: bool = False
    watchlist_open: bool = True
    details_open: bool = True
    panes: list[Pane] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def validate_grid(self):
        """所有格子均可达，主焦点必须存在。"""
        if (
            len(self.panes) != self.grid
            or len({p.pane_id for p in self.panes}) != self.grid
            or self.active_slot > self.grid
        ):
            raise ValueError("grid")
        if self.updated_at:
            datetime.fromisoformat(self.updated_at)
        return self


class Group(Declaration):
    """自选按现有四个基础组及用户分组排列。"""

    name: str = Field(max_length=48)
    keys: list[str] = Field(max_length=80)


class Watchlist(Declaration):
    """一个标的只属于一个组。"""

    schema_version: Literal[1] = 1
    groups: list[Group] = Field(min_length=4, max_length=24)

    @model_validator(mode="after")
    def validate_keys(self):
        """批量报价仍受原有来源、协议与数量约束。"""
        keys = [symbol(key).key for group in self.groups for key in group.keys]
        if len(keys) > 160 or len(set(keys)) != len(keys):
            raise ValueError("watchlist")
        return self


def defaults():
    """空工作区只读展示预置自选。"""
    groups = [
        ["spot:BTCUSDT", "spot:ETHUSDT", "spot:SOLUSDT"],
        ["yahoo:" + s for s in ("SPY", "QQQ", "AAPL", "NVDA", "TSLA", "MSFT")],
        ["yahoo:" + s for s in ("^GSPC", "^N225", "GC=F", "CL=F", "^TNX")],
        ["sh:000300", "sh:600519", "hk:0700.HK"],
    ]
    return Watchlist(groups=[Group(name="", keys=keys) for keys in groups])


class Active(Declaration):
    """激活序号不参与布局的写入版本检查。"""

    layout_id: Id | None = None
    sequence: int = Field(default=0, ge=0)


def digest(data: bytes):
    """使用文件的全部内容识别手改与回滚。"""
    return hashlib.sha256(data).hexdigest()


@lru_cache(maxsize=128)
def _parse(raw: bytes, model):
    """仅复用已校验的相同内容，读者取得独立副本。"""
    return model.model_validate(yaml.safe_load(raw))


def load(path: Path, model):
    """一次读取同时得到版本和经严格校验的声明。"""
    if path.is_symlink() or path.stat().st_size > 262144:
        raise ValueError("invalid_file")
    raw = path.read_bytes()
    data = _parse(raw, model).model_copy(deep=True)
    if isinstance(data, Layout) and path.stem != data.layout_id:
        raise ValueError("layout_id")
    return data, digest(raw)


class Layouts:
    """CLI 与本机 API 共用的文件读写边界。"""

    def __init__(self, settings):
        """遵循工作区路径映射。"""
        self.settings = settings
        self.root = settings.config_root / "market-watch"
        self.runtime = settings.runtime_root / "market-watch"
        self.active_path = self.runtime / "active.json"
        self.list_path = self.root / "watchlist.yaml"

    def lock(self):
        """只在提交和核对目标时加锁。"""
        return exclusive_lock(self.runtime / "config.lock", wait=True)

    def path(self, key):
        """配置文件名只取自受限标识。"""
        return self.root / "layouts" / (identifier.validate_python(key) + ".yaml")

    def active(self):
        """缺记录即使用内置视图。"""
        if not self.active_path.exists():
            return Active()
        return Active.model_validate(read_json(self.active_path))

    def watchlist(self):
        """预置自选的版本为空，首次修改才创建文件。"""
        return (
            load(self.list_path, Watchlist)
            if self.list_path.exists()
            else (defaults(), None)
        )

    def show(self, key):
        """显式打开已保存布局。"""
        return load(self.path(key), Layout)

    def index(self):
        """枚举实际文件，损坏的单项仍可定位，其他布局可继续打开。"""
        rows = []
        for path in sorted((self.root / "layouts").glob("*.yaml")):
            try:
                item, version = load(path, Layout)
                rows.append(
                    dict(layout_id=item.layout_id, name=item.name, version=version)
                )
            except (OSError, ValueError, yaml.YAMLError):
                rows.append(dict(layout_id=path.stem, name=path.stem, version=None))
        return rows

    def _activate(self, key):
        """锁内仅在目标实际变化时递增。"""
        active = self.active()
        if active.layout_id != key:
            active = Active(layout_id=key, sequence=active.sequence + 1)
            atomic_json(self.active_path, active.model_dump())
        return active

    def activate(self, key):
        """允许解除丢失的激活项。"""
        with self.lock():
            if key is not None:
                self.show(key)
            return self._activate(key)

    def save(self, item, expected, activate=False):
        """创建要求缺失，更新要求字节版本一致，无变化不重写。"""
        layout = isinstance(item, Layout)
        path = self.path(item.layout_id) if layout else self.list_path
        with self.lock():
            if path.is_symlink():
                raise ValueError("invalid_file")
            previous, version = (
                load(path, type(item)) if path.exists() else (None, None)
            )
            if version != expected:
                raise Conflict("version_conflict")
            if activate:
                self.active()
            if layout:
                item = item.model_copy(
                    update={"updated_at": previous.updated_at if previous else None}
                )
            if item != previous:
                if layout:
                    item = item.model_copy(update={"updated_at": utc_now()})
                write_yaml(path, item.model_dump(mode="json"))
                item, version = load(path, type(item))
            if layout and activate:
                self._activate(item.layout_id)
            return item, version

    def delete(self, key, expected):
        """激活中的布局不能删除。"""
        with self.lock():
            path = self.path(key)
            if not path.exists() or self.show(key)[1] != expected:
                raise Conflict("version_conflict")
            if self.active().layout_id == key:
                raise Conflict("active_layout")
            path.unlink()
