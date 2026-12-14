"""仅按逐版本复核的归档凭证划分活跃目录。原索引与冻结引用保留。"""

from pathlib import Path

from qrs.data.assets.catalog_contracts import DataKind
from qrs.io import read_json, sha256_file


def verified_archives(settings, *, full=False):
    """验证独立副本、原件与复核表。重建及诊断完整重算，平时核对文件身份。"""
    root = settings.storage_root / "archives" / "dataset-versions"
    review = root / "reviewed.json"
    if not review.exists():
        return {}
    result, errors = {}, []
    for record in read_json(review)["versions"]:
        try:
            key = tuple(record["identity"])
            source, dataset, revision = key
            original = (
                settings.data_sources_root
                / source
                / "datasets"
                / dataset
                / "revisions"
                / revision
            )
            archived = root / record["manifest"]
            receipt_path = archived / "archive-receipt.json"
            if (
                any(
                    Path(x).name != x or x in ("", ".", "..")
                    for x in (*key, record["manifest"])
                )
                or key in result
                or sha256_file(receipt_path) != record["receipt"]
            ):
                raise ValueError("复核身份或凭证摘要不符")
            receipt = read_json(receipt_path)
            manifest = read_json(original / "manifest.json")
            kind = manifest.get("data_kind", manifest.get("data_type", "equity_bars"))
            if (
                kind in DataKind
                or receipt["kind"] != kind
                or tuple(manifest[k] for k in ("source_id", "dataset_id", "revision"))
                != key
            ):
                raise ValueError("复核版本不属于指定退场类型或原件身份不符")
            if (
                tuple(receipt["identity"]) != key
                or receipt["files"]["manifest.json"] != record["manifest"]
            ):
                raise ValueError("归档身份不符")
            for folder, label in ((original, "original"), (archived, "copy")):
                expected = receipt["files"]
                if folder.resolve() != folder.absolute() or any(
                    p.is_symlink() for p in folder.rglob("*")
                ):
                    raise ValueError("归档路径包含链接")
                files = {
                    str(p.relative_to(folder))
                    for p in folder.rglob("*")
                    if p.is_file() and p != receipt_path
                }
                if files != set(expected):
                    raise ValueError("归档文件集合变化")
                for name, h in expected.items():
                    path = folder / name
                    st = path.stat()
                    if (
                        full
                        or name == "manifest.json"
                        or record[label].get(name)
                        != [st.st_ino, st.st_size, st.st_ctime_ns]
                    ):
                        if sha256_file(path) != h:
                            raise ValueError("归档内容变化 " + name)
            result[key] = original
        except (ValueError, KeyError, OSError, TypeError) as exc:
            errors.append(f"{record.get('identity')} {exc}")
    if errors:
        raise ValueError("归档核验失败\n" + "\n".join(errors))
    return result
