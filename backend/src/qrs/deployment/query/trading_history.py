"""复用已核验的 Trading 历史分区和派生结果，缓存只存在查询进程内。"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from threading import RLock
from typing import Any

from qrs.deployment.observation.observation_history import (
    read_history,
    read_indexed_prices,
)
from qrs.io import FileIdentity, file_identity


class TradingHistory:
    """保存有界的分区解析与绩效计算，保留对当前发布和源文件的核验。"""

    def __init__(self) -> None:
        """把性能缓存限制在一个查询者内，减少并行请求的重复工作。"""
        self._file_lock = RLock()
        self._result_lock = RLock()
        self._files: OrderedDict[
            tuple[Path, str | None], tuple[FileIdentity, list[dict[str, Any]]]
        ] = OrderedDict()
        self._results: OrderedDict[tuple, Any] = OrderedDict()
        self._views: OrderedDict[tuple, Any] = OrderedDict()

    def partition(
        self, path: Path, instrument_id: str | None = None
    ) -> tuple[FileIdentity, list[dict[str, Any]]]:
        """有证券索引时缓存选中行，旧分区复用已核验的完整内容。"""
        with self._file_lock:
            for _ in range(2):
                identity = file_identity(path)
                complete = path, None
                selection = path, instrument_id
                for key in (complete, selection):
                    cached = self._files.get(key)
                    if cached is not None and cached[0] == identity:
                        self._files.move_to_end(key)
                        return cached
                key = selection
                rows = (
                    read_indexed_prices(path, instrument_id)
                    if instrument_id is not None
                    else None
                )
                if rows is None:
                    key = complete
                    rows = read_history(path)
                if file_identity(path) == identity:
                    break
            else:
                raise ValueError("账户历史分区正在更新，请重新查询")
            self._files[key] = identity, rows
            self._files.move_to_end(key)
            if len(self._files) > 128:
                self._files.popitem(last=False)
            return identity, rows

    def result[T](self, key: tuple, compute: Callable[[], T]) -> T:
        """同一事实和口径只成功计算一次，失败不会留在缓存中。"""
        with self._result_lock:
            cache = self._views if key[0] == "view" else self._results
            limit = 8 if key[0] == "view" else 32
            if key not in cache:
                cache[key] = compute()
                if len(cache) > limit:
                    cache.popitem(last=False)
            cache.move_to_end(key)
            return cache[key]
