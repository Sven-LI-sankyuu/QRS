"""单次读取共享证据核验。只读投影按原件身份复用清单，操作结束丢弃授权判断。

缓存只保存文件内容与身份，不保存授权结论；当前许可每次消费重新判断。
操作中途许可文件变化时拒绝返回，调用方可重新发起完整读取。
"""

import hashlib
import json
from collections import OrderedDict
from contextvars import ContextVar
from copy import deepcopy
from functools import lru_cache, wraps
from threading import Lock

from pydantic import BaseModel

from qrs.io import file_identity

from .paths import DatasetIntegrityError

_operation = ContextVar("feed_evidence_operation", default=None)
_projection = ContextVar("feed_evidence_projection", default=False)


def verify_operation_inputs():
    """返回或持久化之前复核本次用过的证据和许可，变化时拒绝本次结果。"""
    context = _operation.get()
    if context is None:
        return
    for path, identity in context["inputs"]:
        if file_identity(path) != identity:
            raise ValueError("读取期间证据文件变化")
    for path, identity in context["authorization"].items():
        current = file_identity(path) if path.exists() else None
        if current != identity:
            raise PermissionError("读取期间数据许可变化，须重新核验")


def read_operation(function):
    """将嵌套读取限定在同一次操作，许可改变不能沿用先前判断。"""

    @wraps(function)
    def wrapped(*args, **kwargs):
        """嵌套入口共享证据，最外层返回前复核全部许可文件身份。"""
        if _operation.get() is not None:
            return function(*args, **kwargs)
        context = {"files": {}, "inputs": set(), "authorization": {}}
        token = _operation.set(context)
        try:
            result = function(*args, **kwargs)
            verify_operation_inputs()
            return result
        finally:
            _operation.reset(token)

    return wrapped


def read_projection(function):
    """只供不修改、不返回原件的查询使用。原件共享到投影结束，权限每次重验。"""

    @wraps(function)
    @read_operation
    def wrapped(*args, **kwargs):
        """只读范围内共享清单，离开后恢复普通读取的副本隔离。"""
        token = _projection.set(True)
        try:
            return function(*args, **kwargs)
        finally:
            _projection.reset(token)

    return wrapped


def track_authorization(path):
    """只跟踪许可文件的身份；不复用此前得到的允许或拒绝结论。"""
    context = _operation.get()
    # 纯展示只在入口和交付前核对同一许可，避免在 SQL 逐行筛选时反复访问文件系统。
    if context is not None and _projection.get() and path in context["authorization"]:
        return context["authorization"][path]
    identity = file_identity(path) if path.exists() else None
    if context is not None:
        prior = context["authorization"].setdefault(path, identity)
        if prior != identity:
            raise PermissionError("读取期间数据许可变化，须重新核验")
    return identity


class _FeedHeader(BaseModel, frozen=True, strict=True):
    """就绪检查只消费发布身份和覆盖。解析器跳过逐证券分区和数百万个业务键。"""

    feed_id: str
    revision: str
    audit_state: str
    start: str
    end_exclusive: str
    created_at: str


@lru_cache(maxsize=64)
def _verified_header(path, identity, digest):
    """文件替换、原地改写或登记摘要变化均须重读并校验整份原件。"""
    cached = _lookup(path, identity)
    if cached is not None:
        value, actual, _ = cached
    else:
        raw = path.read_bytes()
        actual = hashlib.sha256(raw).hexdigest()
    if actual != digest:
        raise DatasetIntegrityError(f"证据 SHA-256 摘要不匹配: {path.name}")
    if file_identity(path) != identity:
        raise ValueError("读取期间证据文件变化")
    if cached is not None:
        return _FeedHeader.model_validate(value)
    return _FeedHeader.model_validate_json(raw)


def feed_header(path, digest):
    """只复用核验过的不可变字段，授权、时效和登记内容仍由当前请求判断。"""
    identity = file_identity(path)
    header = _verified_header(path, identity, digest)
    if file_identity(path) != identity:
        raise ValueError("读取期间证据文件变化")
    if (context := _operation.get()) is not None:
        context["inputs"].add((path, identity))
    return header.model_dump()


# 大清单和原生源清单共用上限，按原文件字节数计费。只在同一分片内合并并发首次解析。
_manifests: OrderedDict = OrderedDict()
_manifest_lock = Lock()
_decode_locks = [Lock() for _ in range(16)]


def _lookup(path, identity):
    """只在查找和调整淘汰顺序时持锁，状态请求不排队等待行情解码。"""
    key = path, identity
    with _manifest_lock:
        if key in _manifests:
            _manifests.move_to_end(key)
            return _manifests[key]
    return None


def _decode_manifest(path, identity):
    """按文件身份保存原件和摘要，已验明的字符串数组可独立浅复制。"""
    key = path, identity
    with _decode_locks[hash(key) % len(_decode_locks)]:
        cached = _lookup(path, identity)
        if cached is not None:
            return cached
        raw = path.read_bytes()
        value = json.loads(raw)
        vectors = []
        if isinstance(value, dict) and isinstance(value.get("partitions"), list):
            for entry in value["partitions"]:
                keys = entry.get("selected_keys") if isinstance(entry, dict) else None
                if isinstance(keys, list) and all(isinstance(k, str) for k in keys):
                    vectors.append(keys)
        if file_identity(path) != identity:
            raise ValueError("读取期间证据文件变化")
        decoded = value, hashlib.sha256(raw).hexdigest(), vectors
        with _manifest_lock:
            _manifests[key] = decoded
            while (
                len(_manifests) > 64 or sum(i[2] for _, i in _manifests) > 384 * 1024**2
            ):
                _manifests.popitem(last=False)
        return decoded


def _parse_evidence(path, identity, shared):
    """只读投影复用解析。普通读取保持可变副本，零散小文件直接读取。"""
    size = identity[2]
    if (
        path.name == "manifest.json"
        and (shared or size >= 64 * 1024**2)
        and 256 * 1024 <= size <= 192 * 1024**2
    ):
        value, actual, vectors = _decode_manifest(path, identity)
        if not shared:
            value = deepcopy(value, {id(keys): keys.copy() for keys in vectors})
        return value, actual
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def evidence_json(path, digest=None):
    """同一操作只解析并验证一次同一文件，文件替换后重新核对。"""
    identity = file_identity(path)
    shared = _projection.get()
    key = (path, identity, shared)
    context = _operation.get()
    if context is not None and key in context["files"]:
        value, actual = context["files"][key]
    else:
        value, actual = _parse_evidence(path, identity, shared)
    if digest is not None and actual != digest:
        raise DatasetIntegrityError(f"证据 SHA-256 摘要不匹配: {path.name}")
    if file_identity(path) != identity:
        raise ValueError("读取期间证据文件变化")
    if context is not None:
        context["inputs"].add((path, identity))
        context["files"][key] = (value, actual)
    return value


def feed_manifest(row):
    """索引只定位证据，清单必须与原登记摘要相符。"""
    from pathlib import Path

    manifest = evidence_json(
        Path(row["path"]) / "manifest.json", row["manifest_sha256"]
    )
    if (
        manifest.get("feed_id") != row["feed_id"]
        or manifest.get("revision") != row["revision"]
        or manifest.get("source_id") != "data_feed"
        or manifest.get("dataset_id") != row["feed_id"]
    ):
        raise ValueError("标准源清单身份与索引不一致")
    return manifest
