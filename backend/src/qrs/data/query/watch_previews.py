"""看盘预览的目标、输入与版本核对。查询只读源码摘要和结果，不执行公式。"""

import json
import sys
from pathlib import Path

from pydantic import Field, FiniteFloat, model_validator

from qrs.data.query.watch_layouts import (
    Conflict,
    Declaration,
    Id,
    Indicator,
    digest,
    identifier,
)
from qrs.data.sources.watch_symbols import SECONDS, WatchBar, WatchSymbol, symbol
from qrs.io import file_identity, read_json
from qrs.storage.workspace_sources import source_files


def version(value):
    """稳定序列化计算条件，忽略字典键顺序。"""
    return digest(json.dumps(value, sort_keys=True, allow_nan=False).encode())


class Inputs(Declaration):
    """保留完整来源身份和实际 K 线，供浏览器按时间和 OHLCV 逐根核对。"""

    item: WatchSymbol
    interval: str
    bars: list[WatchBar] = Field(min_length=1, max_length=20000)

    @model_validator(mode="after")
    def validate_times(self):
        """时间严格递增，连续市场缺口必须显式分段。"""
        if (
            self.item != symbol(self.item.key)
            or self.interval not in self.item.intervals
        ):
            raise ValueError("identity")
        step = SECONDS[self.interval]
        for i, bar in enumerate(self.bars):
            if self.item.provider == "binance" and (
                bar.end - bar.time != step
                or (bar.time + (259200 if self.interval == "1w" else 0)) % step
            ):
                raise ValueError("interval")
            if i:
                previous = self.bars[i - 1]
                if previous.end > bar.time or not previous.closed:
                    raise ValueError("time")
                if (
                    self.item.provider == "binance"
                    and previous.end != bar.time
                    and not bar.gap
                ):
                    raise ValueError("gap")
        if sum(b.gap for b in self.bars) > 255:
            raise ValueError("too_many_gaps")
        return self


class Output(Declaration):
    """各段只在声明的预热期允许缺值，所有输出严格对齐原始输入。"""

    warmup: int = Field(ge=0, le=20000)
    lines: dict[Id, list[FiniteFloat | None]] = Field(min_length=1, max_length=8)

    def check(self, bars):
        """发布与读取时核验一致的长度与分段。"""
        if any(len(v) != len(bars) for v in self.lines.values()):
            raise ValueError("length")
        start = 0
        for i, bar in enumerate(bars):
            if bar.gap:
                start = i
            if any(
                (values[i] is None) != (i - start < self.warmup)
                for values in self.lines.values()
            ):
                raise ValueError("warmup_or_invalid_value")


class Preview(Declaration):
    """一个原子结果，包含输入版本、代码版本与生成时间。"""

    target: str
    source_version: str
    input_version: str
    created_at: str
    inputs: Inputs
    output: Output

    @model_validator(mode="after")
    def validate_preview(self):
        """拒绝时间、数值或输入版本不一致的缓存。"""
        self.output.check(self.inputs.bars)
        if self.input_version != version(self.inputs.model_dump()):
            raise ValueError("input_version")
        return self


def source(settings, name):
    """复用登记时的源码清单，未登记包只按因子目录中的规范路径解析。"""
    root = settings.workspace_root
    if root is None:
        raise ValueError("workspace")
    name = identifier.validate_python(name)
    specs = read_json(root / "qrs-workspace.json").get("entries", {}).get("factor", {})
    path = Path("factors") / name
    if not (root / path).exists():
        path = path.with_suffix(".py")
    spec = specs.get(name, dict(source=str(path)))
    if not Path(spec["source"]).is_relative_to("factors"):
        raise ValueError("factor_source")
    entry, files = source_files(root, spec)
    shared = digest(Path(__file__).with_name("indicators.py").read_bytes())
    return entry, files, version([spec, files, sys.version, shared])


def binding(pane, layer):
    """外观变化不改变计算身份。"""
    return version(
        [
            pane.pane_id,
            symbol(pane.key).model_dump(),
            pane.interval,
            pane.range,
            layer.layer_id,
            layer.indicator_id,
            layer.parameters,
        ]
    )


def target(store, key, pane_id, layer_id):
    """读取最新声明，按稳定标识定位，禁止按已过期的位置回挂。"""
    layout, _ = store.show(key)
    for pane in layout.panes:
        if pane.pane_id == pane_id:
            for layer in pane.layers:
                if layer.layer_id == layer_id and isinstance(layer, Indicator):
                    return pane, layer
    raise Conflict("target_changed")


def location(store, key, pane_id, layer_id):
    """每个目标独立持有请求凭据和上次成功结果。"""
    root = store.settings.runtime_root / "market-watch-overlays"
    return (
        root
        / identifier.validate_python(key)
        / identifier.validate_python(pane_id)
        / identifier.validate_python(layer_id)
    )


def revisions(store, layout):
    """轮询仅比较文件身份和代码版本，避免每秒传输整段行情。"""
    stamps = {}
    for pane in layout.panes:
        for layer in pane.layers:
            if not isinstance(layer, Indicator):
                continue
            directory = location(store, layout.layout_id, pane.pane_id, layer.layer_id)
            try:
                code = source(store.settings, layer.indicator_id)[2]
                files = [
                    file_identity(p) if p.exists() else None
                    for p in (directory / "result.json", directory / "request.json")
                ]
                stamp = version(
                    [binding(pane, layer), code, files, sorted(layer.plot_spec.lines)]
                )
            except (OSError, ValueError, KeyError, TypeError):
                stamp = "invalid"
            stamps[f"{pane.pane_id}:{layer.layer_id}"] = stamp
    return stamps


def read_preview(store, key, pane_id, layer_id):
    """返回同一声明的核验结果。更新失败时可继续查看上次有效值。"""
    pane, layer = target(store, key, pane_id, layer_id)
    directory = location(store, key, pane_id, layer_id)
    request = directory / "request.json"
    result = directory / "result.json"
    signature = binding(pane, layer)
    state = read_json(request) if request.exists() else {}
    status = state.get("state") if state.get("target") == signature else None
    if not result.exists():
        return dict(
            state=status if status in {"failed", "running"} else "pending", preview=None
        )
    try:
        if result.stat().st_size > 16000000 or result.is_symlink():
            raise ValueError("size")
        preview = Preview.model_validate_json(result.read_bytes())
        code = source(store.settings, layer.indicator_id)[2]
        if (
            preview.target != signature
            or preview.source_version != code
            or preview.inputs.item != symbol(pane.key)
            or preview.inputs.interval != pane.interval
        ):
            return dict(state="stale", preview=None)
        if set(layer.plot_spec.lines) - set(preview.output.lines):
            raise ValueError("plot")
        return dict(state=status or "ready", preview=preview)
    except (OSError, ValueError, TypeError, KeyError):
        return dict(state="failed", preview=None)
