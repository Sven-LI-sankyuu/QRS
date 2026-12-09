"""运行可恢复的工程性能样本，完整计算369项并分开报告搬运和计算时间。"""

from __future__ import annotations

import gc
import json
import os
import platform
import resource
import statistics
import time
from pathlib import Path

from qrs.data.assets.demo.demo_library_fixture import numeric_library_panels

from .execution import evaluate_batch


def benchmark(profile: str, backend: str, *, repeats: int = 3) -> dict:
    """以发行包内冻结的规模测量一个设备，预热一次后报告全部重复和中位数。"""
    from ..library.catalogs import entries, formula

    path = Path(__file__).parents[1] / "library/catalogs/benchmark-contract.json"
    contract = json.loads(path.read_text())
    expected_threads = str(contract["cpu_threads"])
    thread_keys = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
    if any(os.environ.get(key) != expected_threads for key in thread_keys):
        raise ValueError(
            "性能合同要求显式设置 OMP_NUM_THREADS=1 "
            "OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1"
        )
    if backend == "torch_cuda_f64":
        import torch

        torch.set_num_threads(contract["cpu_threads"])
    allowed = {"small_interactive", "daily_cross_section", "intraday_long_sequence"}
    if profile not in allowed or type(repeats) is not int or repeats < 1:
        raise ValueError("未知性能样本或重复次数无效")
    rows, assets = contract[profile]
    panels = numeric_library_panels(rows, assets, group_sizes=(32, 16, 8))
    formulas = {key: formula(key) for key in entries()}
    measurements = []
    for _ in range(contract["warmups"] + repeats):
        gc.collect()
        started = time.perf_counter()
        result = evaluate_batch(formulas, panels, backend=backend)
        record = {
            key: value
            for key, value in result.diagnostics.items()
            if key not in {"formulas", "discrete_node_hashes"}
        }
        record.update(
            wall_seconds=time.perf_counter() - started,
            cpu_process_peak_rss_bytes=resource.getrusage(
                resource.RUSAGE_SELF
            ).ru_maxrss
            * 1024,
            cpu_memory_peak_scope="cumulative_process_peak",
            formulas_with_finite_output=sum(
                row["finite_count"] > 0
                for row in result.diagnostics["formulas"].values()
            ),
        )
        measurements.append(record)
        del result
    warm = measurements[contract["warmups"] :]
    return {
        "profile": profile,
        "backend": backend,
        "shape": [rows, assets],
        "formula_count": len(formulas),
        "contract": contract,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "thread_environment": {key: os.environ.get(key) for key in thread_keys},
        "cold": measurements[0],
        "warm": warm,
        "median_including_transfer_seconds": statistics.median(
            row["including_transfer_seconds"] for row in warm
        ),
    }
