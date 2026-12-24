"""在单次读取中复用已核验的不可变证据，操作结束立即丢弃。

缓存只保存文件内容与身份，不保存授权结论；当前许可每次消费重新判断。
操作中途许可文件变化时拒绝返回，调用方可重新发起完整读取。
"""

import hashlib
import json
from contextvars import ContextVar
from functools import wraps

from qrs.io import file_identity

from .paths import DatasetIntegrityError

_operation = ContextVar("feed_evidence_operation", default=None)


def verify_operation_inputs():
    """返回或持久化之前复核本次用过的证据和许可，变化时拒绝本次结果。"""
    context = _operation.get()
    if context is None:
        return
    for path, identity in context["files"]:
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
        context = {"files": {}, "authorization": {}}
        token = _operation.set(context)
        try:
            result = function(*args, **kwargs)
            verify_operation_inputs()
            return result
        finally:
            _operation.reset(token)

    return wrapped


def track_authorization(path):
    """只跟踪许可文件的身份；不复用此前得到的允许或拒绝结论。"""
    identity = file_identity(path) if path.exists() else None
    context = _operation.get()
    if context is not None:
        prior = context["authorization"].setdefault(path, identity)
        if prior != identity:
            raise PermissionError("读取期间数据许可变化，须重新核验")
    return identity


def evidence_json(path, digest=None):
    """同一操作只解析并验证一次同一文件，文件替换后重新核对。"""
    identity = file_identity(path)
    key = (path, identity)
    context = _operation.get()
    if context is not None and key in context["files"]:
        value, actual = context["files"][key]
    else:
        raw = path.read_bytes()
        actual = hashlib.sha256(raw).hexdigest()
        value = json.loads(raw)
    if digest is not None and actual != digest:
        raise DatasetIntegrityError(f"证据 SHA-256 摘要不匹配: {path.name}")
    if file_identity(path) != identity:
        raise ValueError("读取期间证据文件变化")
    if context is not None:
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
