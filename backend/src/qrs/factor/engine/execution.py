"""批量执行已冻结公式，集中核查输入并保存逐条数值和设备事实。

本模块只消费对齐面板和显式成员掩码。数据版本、可知时间以及实验登记由
调用层负责，计算中不访问 Registry、网络或文件系统。
"""

from __future__ import annotations

import hashlib
import time
import warnings
from collections import Counter
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .numerical import ArrayBackend
from .syntax import Formula, Node


@dataclass(frozen=True)
class BatchResult:
    """返回每项完整网格、数学状态计数和实际设备执行事实。"""

    values: dict[str, pd.DataFrame]
    diagnostics: dict
    states: dict[str, pd.DataFrame]


def evaluate_batch(
    formulas: dict[str, Formula],
    panels: dict[str, pd.DataFrame],
    *,
    membership: pd.DataFrame | None = None,
    backend: str = "numpy_f64",
    chunk_rows: int = 256,
) -> BatchResult:
    """全量预检后批量求值；任一能力缺失使整个请求明确失败。"""
    request_started = time.perf_counter()
    if not formulas or not panels:
        raise ValueError("公式集合和输入面板必须非空")
    template = next(iter(panels.values()))
    original_columns = template.columns
    if (
        template.empty
        or not template.index.is_unique
        or not template.columns.is_unique
        or not template.index.is_monotonic_increasing
    ):
        raise ValueError("输入时间须唯一递增，标的列须唯一，网格须非空")
    required = set().union(*(formula.root.fields for formula in formulas.values()))
    missing = required - set(panels)
    if missing:
        raise ValueError(f"整批公式缺少必需输入: {sorted(missing)}")
    groups = required & {"sector", "industry", "subindustry"}
    for name in required:
        frame = panels[name]
        if not frame.index.equals(template.index) or not frame.columns.equals(
            template.columns
        ):
            raise ValueError(f"输入网格未对齐: {name}")
        if name not in groups:
            if (
                not all(pd.api.types.is_numeric_dtype(dtype) for dtype in frame.dtypes)
                or np.isinf(frame.to_numpy(dtype=float)).any()
            ):
                raise ValueError(f"输入须为有限数值或缺失: {name}")
    if membership is None:
        membership = pd.DataFrame(True, index=template.index, columns=template.columns)
    if (
        not membership.index.equals(template.index)
        or not membership.columns.equals(template.columns)
        or membership.isna().any().any()
        or any(not pd.api.types.is_bool_dtype(dtype) for dtype in membership.dtypes)
    ):
        raise ValueError("成员掩码须为完整对齐的布尔面板")
    order = sorted(template.columns)
    panels = {name: frame.reindex(columns=order) for name, frame in panels.items()}
    membership = membership.reindex(columns=order)
    template = next(iter(panels.values()))
    started = time.perf_counter()
    executor = ArrayBackend(backend, chunk_rows=chunk_rows)
    nodes = set()

    def collect(node, source):
        """枚举实际共享节点，给出缓冲区及滚动工作区的保守估计。"""
        key = (source, node)
        if key in nodes:
            return
        nodes.add(key)
        for child in node.args:
            collect(child, source)

    for item in formulas.values():
        collect(item.root, item.source)
    max_window = max(
        (
            int(node.value)
            for _, node in nodes
            if node.op == "Constant"
            and isinstance(node.value, int)
            and 0 < node.value <= 100000
        ),
        default=1,
    )
    estimated_bytes = int(
        (len(nodes) + len(required) + 2 * len(formulas)) * template.size * 8
        + min(chunk_rows, len(template)) * len(template.columns) * max_window * 8 * 12
    )
    if executor.torch:
        executor.torch.cuda.synchronize()
        free_bytes, _ = executor.torch.cuda.mem_get_info()
        if estimated_bytes > free_bytes:
            raise MemoryError(
                f"显式GPU批量请求估计需要{estimated_bytes}字节，可用{free_bytes}字节；请显式调整时间块或候选批次"
            )
        executor.torch.cuda.reset_peak_memory_stats()
    transferred = time.perf_counter()
    inputs = {}
    labels = set()
    for name in sorted(required):
        frame = panels[name]
        if name in groups:
            codes, unique = pd.factorize(frame.to_numpy().ravel(), sort=True)
            encoded = codes.reshape(frame.shape).astype(float)
            encoded[encoded < 0] = np.nan
            labels.update(range(len(unique)))
            inputs[name] = executor.array(encoded)
        else:
            inputs[name] = executor.array(frame.to_numpy(dtype=float))
    executor.group_labels = sorted(labels)
    mask = executor.array(membership.to_numpy()) != 0
    if executor.torch:
        executor.torch.cuda.synchronize()
    compute_started = time.perf_counter()
    # 同一子节点可在一个父节点中出现多次。输出由 outputs 单独持有。
    remaining = Counter(
        (source, child)
        for source, parent in nodes
        for child in parent.args
        if child.op not in {"Field", "Constant"}
    )
    roots = {(item.source, item.root) for item in formulas.values()}
    cache = {}
    peak_nodes = 0
    discrete = {}

    def record_discrete(source, node, value):
        """释放数组前固定所有离散分支摘要，便于核对不同设备上的实际选择。"""
        actual = executor.numpy(value).astype("<f8")
        finite = np.isfinite(actual)
        payload = finite.tobytes() + np.where(finite, actual, 0).tobytes()
        identity = hashlib.sha256((source + repr(node)).encode()).hexdigest()
        discrete[identity] = hashlib.sha256(payload).hexdigest()

    computed_nodes = 0

    def visit(node: Node, source: str):
        """以来源语义和不可变节点作为共享计算键。"""
        nonlocal computed_nodes, peak_nodes
        if node.op == "Constant":
            return node.value
        if node.op == "Field":
            return inputs[node.value]
        key = (source, node)
        if key not in cache:
            arguments = [visit(arg, source) for arg in node.args]
            cache[key] = executor.clean(executor.apply(node, arguments, source, mask))
            if executor.torch and (
                not cache[key].is_cuda or cache[key].dtype != executor.torch.float64
            ):
                raise RuntimeError(f"GPU节点未保持CUDA float64合同: {node.op}")
            computed_nodes += 1
            peak_nodes = max(peak_nodes, len(cache))
            if node.kind == "boolean" or node.op in {"TsArgMax", "TsArgMin", "Sign"}:
                record_discrete(source, node, cache[key])
            for child in node.args:
                if child.op in {"Field", "Constant"}:
                    continue
                used = (source, child)
                remaining[used] -= 1
                if not remaining[used] and used not in roots:
                    del cache[used]
        return cache[key]

    outputs, counts = {}, {}
    try:
        with warnings.catch_warnings(), np.errstate(all="ignore"):
            warnings.simplefilter("ignore", RuntimeWarning)
            for key, formula in formulas.items():
                result = visit(formula.root, formula.source)
                if not hasattr(result, "shape") or result.shape != template.shape:
                    raise ValueError(f"公式 {key} 输出须为完整二维网格")
                outputs[key] = result
    finally:
        # 递归函数会自引用。即时拆掉闭包，失败路径也不等待垃圾回收释放设备数组。
        visit = None
    if executor.torch:
        executor.torch.cuda.synchronize()
    computed = time.perf_counter()
    frames, states = {}, {}
    for key, result in outputs.items():
        values = executor.numpy(result).astype(float)
        frames[key] = pd.DataFrame(
            values, index=template.index, columns=template.columns
        ).reindex(columns=original_columns)
        finite = np.isfinite(values)
        history = formulas[key].root.history
        warmup = np.zeros(values.shape, dtype=bool)
        warmup[:history] = True
        missing = np.zeros(values.shape, dtype=bool)
        for field in formulas[key].root.fields:
            missing |= panels[field].isna().to_numpy()
        missing = (
            pd.DataFrame(missing)
            .rolling(history + 1, min_periods=1)
            .max()
            .to_numpy(dtype=bool)
        )
        undefined = ~finite
        status = np.full(values.shape, "valid", dtype=object)
        status[undefined] = "mathematically_undefined"
        status[undefined & missing] = "input_missing"
        status[undefined & warmup] = "warmup"
        states[key] = pd.DataFrame(
            status, index=template.index, columns=template.columns
        ).reindex(columns=original_columns)
        counts[key] = {
            "grid_count": int(values.size),
            "finite_count": int(finite.sum()),
            "undefined_count": int((~finite).sum()),
            "warmup_count": int((undefined & warmup).sum()),
            "input_missing_count": int((undefined & ~warmup & missing).sum()),
            "mathematically_undefined_count": int(
                (undefined & ~warmup & ~missing).sum()
            ),
            "distinct_count": int(np.unique(values[finite]).size),
            "history_bars": formulas[key].root.history,
            "recursive": formulas[key].root.recursive,
            "semantics_version": formulas[key].semantics_version,
            "canonical_hash": formulas[key].canonical_hash,
        }
    peak = executor.torch.cuda.max_memory_allocated() if executor.torch else None
    if executor.torch:
        executor.torch.cuda.synchronize()
    finished = time.perf_counter()
    diagnostics = {
        "requested_backend": backend,
        "actual_backend": backend,
        "device": executor.torch.cuda.get_device_name() if executor.torch else "CPU",
        "dtype": "float64",
        "torch_version": executor.torch.__version__ if executor.torch else None,
        "cuda_version": executor.torch.version.cuda if executor.torch else None,
        "cuda_computed_nodes": computed_nodes if executor.torch else 0,
        "computed_nodes": computed_nodes,
        "peak_cached_nodes": peak_nodes,
        "discrete_node_hashes": discrete,
        "candidate_count": len(formulas),
        "chunk_rows": chunk_rows,
        "peak_device_bytes": peak,
        "estimated_peak_bytes": estimated_bytes,
        "validation_seconds": started - request_started,
        "startup_seconds": transferred - started,
        "input_transfer_seconds": compute_started - transferred,
        "compute_seconds": computed - compute_started,
        "output_transfer_seconds": finished - computed,
        "including_transfer_seconds": finished - transferred,
        "formulas": counts,
    }
    return BatchResult(frames, diagnostics, states)
