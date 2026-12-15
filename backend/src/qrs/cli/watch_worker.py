"""仅由本机 CLI 启动的计算子进程。在冻结副本上逐段调用受信工作区公式。"""

import importlib
import json
import math
import resource
import sys
from pathlib import Path

import pandas as pd


def compute(module, rows, parameters):
    """按缺口切分，严格核对时间索引和预热空值。"""
    frame = pd.DataFrame(rows).set_index("time")
    warmup = module.watch_warmup(parameters)
    if type(warmup) is not int or not 0 <= warmup <= 20000:
        raise ValueError("warmup")
    lines = {}
    for _, part in frame.groupby(frame.gap.cumsum()):
        index = part.index.copy()
        values = module.watch_indicator(
            part[["open", "high", "low", "close", "volume"]].copy(), parameters
        )
        if (
            not isinstance(values, dict)
            or not 1 <= len(values) <= 8
            or (lines and lines.keys() != values.keys())
        ):
            raise ValueError("lines")
        for key, series in values.items():
            if (
                not isinstance(key, str)
                or not isinstance(series, pd.Series)
                or not series.index.equals(index)
                or not pd.api.types.is_numeric_dtype(series)
            ):
                raise ValueError("index_or_type")
            line = lines.setdefault(key, [])
            for i, value in enumerate(series):
                if i < warmup and pd.isna(value):
                    line.append(None)
                elif i >= warmup and math.isfinite(value):
                    line.append(float(value))
                else:
                    raise ValueError("not_finite_or_wrong_warmup")
    return dict(warmup=warmup, lines=lines)


def main():
    """限定输出文件，调用固定入口，不从网页或参数接受模块名。"""
    resource.setrlimit(resource.RLIMIT_FSIZE, (8_000_000, 8_000_000))
    data = json.loads(Path("input.json").read_bytes())
    sys.path.insert(0, str(Path.cwd() / "src"))
    module = importlib.import_module(data["module"])
    result = compute(module, data["rows"], data["parameters"])
    Path("output.json").write_text(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
