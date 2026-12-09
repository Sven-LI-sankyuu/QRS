"""按精确字节上限切分进程输出，当前文件与备份合计五份。"""

import re
from pathlib import Path


def last_error_line(path: Path) -> str | None:
    """只读日志尾部，提取最后一条错误，跳过堆栈代码行及常规状态行。"""
    if not path.exists():
        return None
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 16384))
        lines = stream.read().decode(errors="replace").splitlines()
    for line in reversed(lines):
        text = line.strip()
        if not text or text.startswith(("File ", "Traceback ", "^")):
            continue
        if re.search(
            r"Error\b|Exception\b|ERROR\b|CRITICAL\b|失败|异常|拒绝|断连", text
        ):
            return text[:180]
    return None


class RotatingLog:
    """无后台线程的有界二进制日志写入器。"""

    def __init__(self, path: Path, size: int = 20_000_000, files: int = 5) -> None:
        """绑定文件路径和总份数，输出目录由管家统一管理。"""
        self.path, self.size, self.files = path, size, files
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, data: bytes) -> None:
        """即使单次输出超大，也将每份严格限制在配置上限内。"""
        while data:
            used = self.path.stat().st_size if self.path.exists() else 0
            if used >= self.size:
                for index in range(self.files - 1, 0, -1):
                    source = (
                        self.path if index == 1 else Path(f"{self.path}.{index - 1}")
                    )
                    if source.exists():
                        source.replace(f"{self.path}.{index}")
                if self.path.exists():
                    self.path.unlink()
                used = 0
            count = min(len(data), self.size - used)
            with self.path.open("ab") as stream:
                stream.write(data[:count])
            data = data[count:]
