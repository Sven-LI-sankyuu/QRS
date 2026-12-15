"""本机 CLI 负责取数、复制受信源码、限时计算和有条件原子发布。"""

import asyncio
import json
import os
import signal
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from qrs.data.query.terminal import Terminal
from qrs.data.query.watch_layouts import Conflict, Indicator, Layout, digest
from qrs.data.query.watch_previews import (
    Inputs,
    Output,
    Preview,
    binding,
    location,
    source,
    target,
    version,
)
from qrs.data.sources.watch_symbols import SECONDS, symbol
from qrs.io import read_json
from qrs.storage.atomic import atomic_json, utc_now
from qrs.storage.locking import ResourceBusy, exclusive_lock


def resolve(settings, value):
    """路径必须指向工作区因子包、其入口文件或单文件模块。"""
    if "/" not in value and not value.endswith(".py"):
        return value
    root = settings.workspace_root
    path = Path(value)
    if not path.exists():
        path = root / path
    path = path.resolve(strict=True)
    rel = path.relative_to(root / "factors")
    key = rel.parts[0].removesuffix(".py")
    specs = read_json(root / "qrs-workspace.json")["entries"].get("factor", {})
    for name, spec in specs.items():
        if (
            (root / spec["source"]) in (path, path.parent)
            and path.name == "__init__.py"
            or root / spec["source"] == path
        ):
            key = name
            break
    entry = source(settings, key)[0]
    if root / entry != (path / "__init__.py" if path.is_dir() else path):
        raise ValueError("factor_path")
    return key


def history_days(pane):
    """与网页相同，命名范围只扩大历史请求，保留默认预热长度。"""
    if isinstance(pane.range, int):
        return pane.range
    days = {
        "1D": 2,
        "5D": 6,
        "1M": 32,
        "3M": 93,
        "6M": 185,
        "YTD": 366,
        "1Y": 367,
        "5Y": 1828,
    }.get(pane.range, 0)
    depth = {"1d": 1827, "1w": 3640}.get(pane.interval)
    if depth is None:
        depth = (
            6000 * SECONDS[pane.interval] / 86400
            if symbol(pane.key).provider == "binance"
            else 7
            if pane.interval == "1m"
            else 30
        )
    return days if days > depth else 0


async def fetch(settings, pane):
    """沿用网页相同的来源与分页，按时间边界向前补齐。"""
    terminal = Terminal(settings)
    item = symbol(pane.key)
    days = history_days(pane)
    page = await terminal.page(item, pane.interval, None, days)
    bars = page.bars[:]
    while page.start > page.since and len(bars) < 20000:
        page = await terminal.page(
            item, pane.interval, page.start, days, since=page.since
        )
        if page.trailing_gap and bars:
            bars[0] = bars[0].model_copy(update={"gap": True})
        bars = page.bars + bars
    return Inputs(item=item, interval=pane.interval, bars=bars[-20000:])


@contextmanager
def capacity(store):
    """两个进程间共享的计算名额，进程退出即释放。"""
    with ExitStack() as stack:
        for i in range(2):
            try:
                stack.enter_context(exclusive_lock(store.runtime / f"worker-{i}.lock"))
            except ResourceBusy:
                continue
            yield
            return
    raise ResourceBusy("indicator_busy")


def check_sessions(inputs):
    """对离线交易所样本复用网页的交易日历，区分休市和数据缺口。"""
    if inputs.item.provider == "binance":
        return
    from qrs.data.sources.watch import slots

    bars = inputs.bars
    start, end = bars[0].time, bars[-1].end
    if end - start > 3654 * 86400:
        raise ValueError("range")
    grid = slots(inputs.item, inputs.interval, start, end)
    indices = {pair: i for i, pair in enumerate(grid.values())}
    previous = None
    for bar in bars:
        index = indices.get((bar.time, bar.end))
        if index is None:
            raise ValueError("session")
        if previous is not None and index != previous + 1 and not bar.gap:
            raise ValueError("gap")
        previous = index


def calculate(settings, entry, files, parameters, bars, timeout):
    """以核对过的源码副本隔离故障。超时终止整个子进程组。"""
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for name, expected in files.items():
            data = (settings.workspace_root / name).read_bytes()
            if digest(data) != expected:
                raise Conflict("source_changed")
            dst = directory / "src" / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        module = entry.parent if entry.name == "__init__.py" else entry.with_suffix("")
        atomic_json(
            directory / "input.json",
            dict(
                module=".".join(module.parts),
                parameters=parameters,
                rows=[b.model_dump() for b in bars],
            ),
        )
        with (directory / "error").open("wb") as error:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(Path(__file__).with_name("watch_worker.py")),
                ],
                cwd=tmp,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=error,
                start_new_session=True,
                env=dict(
                    PATH=os.defpath, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1"
                ),
            )
            try:
                proc.wait(timeout=timeout)
            except BaseException:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise
        if proc.returncode:
            detail = (directory / "error").read_text(errors="replace")[-500:]
            raise ValueError(f"worker {proc.returncode}: {detail}")
        output = directory / "output.json"
        if output.is_symlink() or output.stat().st_size > 8_000_000:
            raise ValueError("output_size")
        result = Output.model_validate_json(output.read_bytes())
        result.check(bars)
        return result


def declare(store, key, slot, name, params, expected, layer_id):
    """首次声明和修改参数均走配置版本检查，单纯刷新不写布局。"""
    layout, current = store.show(key)
    if expected is not None and expected != current:
        raise Conflict("version_conflict")
    if not 1 <= slot <= layout.grid:
        raise ValueError("slot")
    pane = layout.panes[slot - 1]
    candidates = [
        entry_layer
        for entry_layer in pane.layers
        if isinstance(entry_layer, Indicator)
        and entry_layer.indicator_id == name
        and (layer_id is None or layer_id == entry_layer.layer_id)
    ]
    if len(candidates) > 1:
        raise ValueError("specify --layer-id")
    if candidates:
        layer = candidates[0]
    else:
        layer = Indicator(
            type="workspace_indicator",
            layer_id=layer_id or "l" + uuid4().hex,
            indicator_id=name,
        )
        pane.layers.append(layer)
    if params is not None:
        layer.parameters = json.loads(params)
    valid = Layout.model_validate(layout.model_dump(warnings=False))
    if not candidates or params is not None and store.show(key)[0] != valid:
        _, current = store.save(valid, expected)
    return pane, layer, current


def render_indicator(
    store, key, slot, indicator, params, expected, layer_id, file, timeout
):
    """最后发起者才有发布权，计算中只持有限流名额，不占用配置锁。"""
    if not 1 <= timeout <= 120:
        raise ValueError("timeout")
    name = resolve(store.settings, indicator)
    entry, files, code = source(store.settings, name)
    pane, layer, current = declare(store, key, slot, name, params, expected, layer_id)
    args = (store, key, pane.pane_id, layer.layer_id)
    directory = location(*args)
    ticket = directory / "request.json"
    signature = binding(pane, layer)
    request = dict(request_id=uuid4().hex, target=signature, state="running")

    def check():
        """复核所有计算条件，不以激活状态、配色或焦点替代身份。"""
        actual, latest = target(*args)
        if (
            signature != binding(actual, latest)
            or code != source(store.settings, name)[2]
        ):
            raise Conflict("target_changed")
        return latest

    with capacity(store):
        with store.lock():
            check()
            atomic_json(ticket, request)
        try:
            if file:
                if file.stat().st_size > 16000000:
                    raise ValueError("input_size")
                inputs = Inputs.model_validate_json(file.read_bytes())
                check_sessions(inputs)
            else:
                inputs = asyncio.run(fetch(store.settings, pane))
            if inputs.item != symbol(pane.key) or inputs.interval != pane.interval:
                raise ValueError("input_identity")
            bars = inputs.bars
            result = calculate(
                store.settings, entry, files, layer.parameters, bars, timeout
            )
            preview = Preview(
                target=signature,
                source_version=code,
                inputs=inputs,
                created_at=utc_now(),
                input_version=version(inputs.model_dump()),
                output=result,
            )
            with store.lock():
                latest = check()
                if read_json(ticket) != request:
                    raise Conflict("superseded")
                if set(latest.plot_spec.lines) - set(result.lines):
                    raise ValueError("plot")
                atomic_json(directory / "result.json", preview.model_dump())
                atomic_json(ticket, {**request, "state": "ready"})
        except BaseException:
            with store.lock():
                if ticket.exists() and read_json(ticket) == request:
                    atomic_json(ticket, {**request, "state": "failed"})
            raise
    return dict(
        layout_id=key,
        version=current,
        active=store.active().layout_id == key,
        pane_id=pane.pane_id,
        layer_id=layer.layer_id,
        indicator_id=name,
        source_version=code,
        input_version=preview.input_version,
        source="file" if file else inputs.item.provider,
        symbol=pane.key,
        interval=pane.interval,
        start=bars[0].time,
        end=bars[-1].end,
        rows=len(bars),
        warmup=result.warmup,
        forming=not bars[-1].closed,
        gaps=sum(b.gap for b in bars),
        lines=list(result.lines),
        state="computed",
        url=f"/market-watch?layout={key}",
    )
