"""验证物料清单对应的许可原文、同文去重、浏览器字节索引与发行输入。"""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from licenses import render, verify

ROOT = Path(__file__).resolve().parents[2]


class Licenses(unittest.TestCase):
    """用原始字节独立核对检索结果和篡改拒绝路径。"""

    def test_distribution(self):
        """真实清单中每个索引都能还原正文，单独列明的来源证据可定位。"""
        release = ROOT / "release"
        packages = json.loads((release / "sbom.json").read_bytes())["packages"]
        verify(release / "licenses", packages)
        review = json.loads((release / "rights-review.json").read_bytes())
        for item in review["sources"]:
            if "evidence" in item:
                self.assertTrue((ROOT / item["evidence"]).is_file())
            if "source_file" in item:
                self.assertTrue(
                    any(
                        e.get("source") == item["source_file"]
                        and e["path"] == item["evidence"]
                        for p in packages
                        if p["name"] == item["name"]
                        for e in p["license_evidence"]
                    )
                )

    def test_roundtrip(self):
        """版权行、非 ASCII 字符、换行和尾空格均参与去重，包名和路径始终可查。"""
        raw = "署名 © A\r\n \n".encode()
        texts = {
            "node/a-1/LICENSE": raw,
            "node/b-1/COPYING": raw,
            "node/c-1/LICENSE": raw.replace(b"A", b"B"),
            "node/c-1/NOTICE": raw.replace(b"\r", b""),
            "python/d-2/LICENSE": b"no trailing newline",
        }
        files = render(texts)
        self.assertEqual(files, render(dict(reversed(texts.items()))))
        self.assertEqual(files["node.txt"].count(raw), 1)
        index = json.loads(files["index.json"])
        self.assertEqual(set(index), set(texts))
        for name, data in texts.items():
            offset, length = index[name]
            body = files[name.split("/")[0] + ".txt"]
            self.assertEqual(body[offset : offset + length], data)

    def test_tampering(self):
        """内容、索引、包身份、缺项及未登记的追加内容均须拒绝。"""
        source = "node/a-1/NOTICE"
        data = b"original"
        record = {
            "path": "release/licenses/node.txt",
            "source": source,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        package = {
            "name": "a",
            "version": "1",
            "ecosystem": "npm",
            "license_evidence": [record],
        }
        files = render({source: data})
        parent = ROOT / "temp"
        parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            folder = Path(tmp)
            for name, content in files.items():
                (folder / name).write_bytes(content)
            verify(folder, [package])
            for change in (
                {"version": "2"},
                {"license_evidence": []},
                {"license_evidence": [dict(record, sha256="0" * 64)]},
            ):
                with self.assertRaises(ValueError):
                    verify(folder, [{**package, **change}])
            for name, broken in [
                ("node.txt", files["node.txt"].replace(data, b"modified")),
                ("node.txt", files["node.txt"] + b"extra"),
                ("index.json", json.dumps({source: [-1, 8]}).encode()),
            ]:
                (folder / name).write_bytes(broken)
                with self.assertRaises(ValueError):
                    verify(folder, [package])
                (folder / name).write_bytes(files[name])
