"""获取 SEC 官方原文并保存逐文件检查点。

请求统一使用项目联系邮箱和工作区共享的每秒两次限流；已校验文件供暂停恢复
直接复用，HTTP 错误、拦截页和损坏的本地检查点均明确失败。
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from qrs.config import Settings
from qrs.data.transport.provider_transport import wait_for_slot
from qrs.io import read_json, sha256_file, write_json


class SecHttp:
    """提供带白名单、内容检查和持久化检查点的官方下载器。"""

    def __init__(
        self, settings: Settings, root: Path, email: str, timeout: float, attempts: int
    ) -> None:
        """固定部署限流、请求身份和文件根目录。"""
        self.settings, self.root = settings, root
        self.timeout, self.attempts = timeout, attempts
        from qrs.data.transport.transport_policy import build_http_session

        self.session = build_http_session(
            "sec", settings, sec_user_agent=f"QRS research {email}"
        )
        self.session.headers.update(
            {
                "User-Agent": f"QRS research {email}",
                "Accept-Encoding": "gzip, deflate",
            }
        )

    def close(self) -> None:
        """释放连接。"""
        self.session.close()

    def get(self, url: str, relative: str) -> dict[str, Any]:
        """下载或恢复同一 URL，检查点仅在内容完整持久化后写入。"""
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc not in {"www.sec.gov", "data.sec.gov"}
            or parts.query
            or parts.fragment
        ):
            raise ValueError("SEC 下载 URL 不符合官方白名单")
        target = self.root / relative
        if self.root.resolve() not in target.resolve().parents:
            raise ValueError("SEC 文件路径越界")
        checkpoint = target.with_name(target.name + ".download.json")
        if checkpoint.exists():
            entry = read_json(checkpoint)
            if (
                entry["source_url"] != url
                or not target.is_file()
                or sha256_file(target) != entry["sha256"]
            ):
                raise ValueError(f"SEC 已保存文件检查失败: {relative}")
            return entry
        for attempt in range(self.attempts):
            wait_for_slot(self.settings, "sec", 0.125)
            try:
                response = self.session.get(
                    url, timeout=self.timeout, allow_redirects=False
                )
            except (requests.Timeout, requests.ConnectionError):
                if attempt + 1 == self.attempts:
                    raise RuntimeError(f"SEC 网络请求达到重试上限: {url}") from None
                time.sleep(min(2**attempt, 30))
                continue
            if response.status_code in {429, 500, 502, 503, 504}:
                if attempt + 1 == self.attempts:
                    raise RuntimeError(
                        f"SEC HTTP {response.status_code} 达到重试上限: {url}"
                    )
                delay = max(
                    min(2**attempt, 30), float(response.headers.get("Retry-After", 0))
                )
                if delay > 60:
                    raise RuntimeError("SEC 要求等待超过60秒，请稍后恢复")
                time.sleep(delay)
                continue
            if response.status_code != 200:
                raise RuntimeError(f"SEC HTTP {response.status_code}: {url}")
            content = response.content
            media = response.headers.get("Content-Type", "").split(";")[0].lower()
            allowed = (
                {"application/json"}
                if relative.endswith(".json")
                else {
                    "text/html",
                    "application/xhtml+xml",
                    "text/plain",
                    "text/xml",
                    "application/xml",
                }
            )
            if media not in allowed or not content:
                raise ValueError(f"SEC 返回错误媒体类型或空文件: {media} {url}")
            sample = content[:20000].lower()
            if any(
                marker in sample
                for marker in (
                    b"undeclared automated tool",
                    b"request rate threshold exceeded",
                    b"your request originates from",
                )
            ):
                raise ValueError(f"SEC 返回拦截页: {url}")
            if media == "application/json":
                if not isinstance(json.loads(content), dict):
                    raise ValueError("SEC JSON 响应必须为对象")
            elif media in {"text/html", "application/xhtml+xml"} and not (
                b"</html>" in content[-2000:].lower()
                or (
                    relative.endswith("/index.html")
                    and b"<!-- END FILER DIV -->" in content[-2000:]
                )
            ):
                raise ValueError(f"SEC HTML 缺少结束标签，拒绝可能截断的文件: {url}")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".partial")
            temporary.write_bytes(content)
            temporary.replace(target)
            entry = {
                "path": relative,
                "source_url": url,
                "sha256": sha256_file(target),
                "bytes": len(content),
                "media_type": media,
                "retrieved_at": datetime.now(UTC).isoformat(),
            }
            write_json(checkpoint, entry)
            return entry
        raise RuntimeError("SEC 请求未完成")


def load_api(root: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """从完整原始响应读取数据，小数保留其原始十进制文字。"""
    return json.loads((root / entry["path"]).read_bytes(), parse_float=str)


def clone_downloads(
    settings: Settings, request: Any, revision: str, destination: Path
) -> int:
    """将同一冻结请求的已校验下载复制到新版本，解析代码可以重新冻结。"""
    import shutil

    from pydantic import TypeAdapter

    from qrs.data.pipelines.ingestion import _digest, _paths, _verify_files
    from qrs.data.sources.provider_contracts import SafeId

    TypeAdapter(SafeId).validate_python(revision)
    staging, published = _paths(settings, request, revision)
    source = published if published.exists() else staging
    state = read_json(
        source / ("manifest.json" if source == published else "progress.json")
    )
    if state["request_hash"] != _digest(request.model_dump(mode="json")):
        raise ValueError("重新解析要求相同冻结请求，不能混用其他范围")
    for entry in state.get("entries", state.get("completed", {}).values()):
        _verify_files(source, entry)
    copied = 0
    for checkpoint_path in (source / "sec").rglob("*.download.json"):
        entry = read_json(checkpoint_path)
        original = source / entry["path"]
        if (
            source.resolve() not in original.resolve().parents
            or sha256_file(original) != entry["sha256"]
        ):
            raise ValueError("SEC 已下载文件损坏，拒绝复用")
        target = destination / entry["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        write_json(target.with_name(target.name + ".download.json"), entry)
        copied += 1
    return copied
