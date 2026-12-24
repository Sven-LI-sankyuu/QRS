"""复用已核验的 Trading 历史分区和派生结果，缓存只存在查询进程内。"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from threading import RLock
from typing import Any, cast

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
            tuple[Path, str | None],
            tuple[FileIdentity, list[dict[str, Any]], list[bytes] | None],
        ] = OrderedDict()
        self._pending: dict[tuple[Any, ...], Future[Any]] = {}
        self._results: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._views: OrderedDict[tuple[Any, ...], Any] = OrderedDict()

    def partition(
        self, path: Path, instrument_id: str | None = None
    ) -> tuple[FileIdentity, list[dict[str, Any]], list[bytes] | None]:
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
                digests: list[bytes] | None = (
                    None if path.name == "prices.parquet" else []
                )
                rows = (
                    read_indexed_prices(path, instrument_id)
                    if instrument_id is not None
                    else None
                )
                if rows is None:
                    key = complete
                    rows = read_history(path, row_digests=digests)
                if file_identity(path) == identity:
                    break
            else:
                raise ValueError("账户历史分区正在更新，请重新查询")
            self._files[key] = identity, rows, digests
            self._files.move_to_end(key)
            if len(self._files) > 128:
                self._files.popitem(last=False)
            return identity, rows, digests

    def result[T](self, key: tuple[Any, ...], compute: Callable[[], T]) -> T:
        """同一事实和口径只成功计算一次，失败不会留在缓存中。"""
        with self._result_lock:
            cache = self._views if key[0] == "view" else self._results
            limit = 8 if key[0] == "view" else 32
            if key in cache:
                cache.move_to_end(key)
                return cast(T, cache[key])
            pending = self._pending.get(key)
            if pending is None:
                request: Future[T] = Future()
                self._pending[key] = request

        # 相同请求等待同一结果。耗时的行情核验不占用状态、绩效等其他查询的锁。
        if pending is not None:
            return cast(T, pending.result())
        try:
            value = compute()
        except BaseException as error:
            with self._result_lock:
                self._pending.pop(key)
                request.set_exception(error)
            raise
        with self._result_lock:
            self._pending.pop(key)
            cache[key] = value
            if len(cache) > limit:
                cache.popitem(last=False)
            request.set_result(value)
        return value
