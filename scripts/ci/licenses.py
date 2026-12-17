"""生成可直接阅读的第三方许可汇编，并按原包文件名核对各段原始字节。"""

import hashlib
import json
from pathlib import Path

BUNDLES = ("node", "python")


def render(texts: dict[str, bytes]) -> dict[str, bytes]:
    """同一生态内仅合并字节相同的原文。正文前列出全部来源，索引不含标题和分隔符。"""
    index = {}
    files = {}
    for group in BUNDLES:
        sources = {}
        for name in sorted(texts):
            if name.startswith(group + "/"):
                sources.setdefault(texts[name], []).append(name)
        book = bytearray()
        for data, names in sources.items():
            book.extend(("=" * 72 + "\n" + "\n".join(names) + "\n\n").encode())
            for name in names:
                index[name] = [len(book), len(data)]
            book.extend(data)
            book.extend(b"\n\n")
        files[f"{group}.txt"] = bytes(book)
    if index.keys() != texts.keys():
        raise ValueError("许可原文缺少生态分类")
    files["index.json"] = (
        json.dumps(index, ensure_ascii=False, sort_keys=True) + "\n"
    ).encode()
    return files


def verify(directory: Path, packages: list[dict]) -> None:
    """逐项核对包、版本、原文件、字节摘要和汇编全文，拒绝遗漏、错配和额外内容。"""
    files = {f"{g}.txt": (directory / f"{g}.txt").read_bytes() for g in BUNDLES}
    files["index.json"] = (directory / "index.json").read_bytes()
    index = json.loads(files["index.json"])
    texts = {}
    for package in packages:
        group = {"npm": "node", "pypi": "python"}[package["ecosystem"]]
        prefix = f"{group}/{package['name'].replace('/', '+')}-{package['version']}/"
        for record in package["license_evidence"]:
            path = record["path"]
            if "source" in record:
                name = record["source"]
                if (
                    not name.startswith(prefix)
                    or name in texts
                    or path != f"release/licenses/{group}.txt"
                ):
                    raise ValueError(f"许可来源与依赖不符 {name}")
                offset, size = index[name]
                book = files[group + ".txt"]
                if not 0 <= offset < offset + size <= len(book):
                    raise ValueError(f"许可索引越界 {name}")
                data = book[offset : offset + size]
                texts[name] = data
            else:
                name = Path(path).name
                if path != f"release/licenses/standard/{name}" or not name.endswith(
                    ".txt"
                ):
                    raise ValueError(f"标准许可路径无效 {path}")
                data = (directory / "standard" / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != record["sha256"]:
                raise ValueError(f"许可摘要不符 {name}")
    if render(texts) != files:
        raise ValueError("许可汇编或索引与物料清单不一致")
