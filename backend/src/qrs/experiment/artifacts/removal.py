"""归档明确列出的实验并删除活动索引，保留冻结原件和可恢复的身份记录。"""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from qrs.io import file_lock, read_json, read_yaml, sha256_file, write_json


def _protect_references(settings, ids, run_ids):
    """检查活动实验、已发布数值和部署引用，保留有消费者的来源事实。"""

    def references(value):
        """递归检查原始冻结字段，无需迁移无关历史合同。"""
        if isinstance(value, dict):
            if (
                value.get("source_run_id") in run_ids
                or value.get("source_experiment_id") in ids
            ):
                return True
            return any(references(item) for item in value.values())
        return isinstance(value, list) and any(references(item) for item in value)

    published = []
    for path in (settings.data_sources_root / "factor_values/datasets").glob(
        "*/revisions/*/manifest.json"
    ):
        manifest = read_json(path)
        if manifest.get("source_run_id") in run_ids:
            published.append((manifest["dataset_id"], manifest["revision"]))
    if published:
        raise ValueError(f"实验仍被已发布因子值引用：{published}")
    for path in settings.experiments_root.glob("*/experiment.yaml"):
        if path.parent.name in ids:
            continue
        content = read_yaml(path)
        if references(content):
            raise ValueError(f"其他实验仍引用待清理来源：{path.parent.name}")
    for root in [
        settings.storage_root / "deployments",
        settings.config_root / "deployments",
    ]:
        for path in [*root.rglob("*.yaml"), *root.rglob("deployment.json")]:
            content = read_json(path) if path.suffix == ".json" else read_yaml(path)
            if references(content):
                raise ValueError(f"部署仍引用待清理实验：{path}")


def _recover_removals(settings, registry):
    """中断后在独占锁内恢复原目录与索引，后续请求可以安全重试。"""
    for journal in (settings.storage_root / "archives/experiments").glob(
        "removal-*/journal.json"
    ):
        state = read_json(journal)
        if state["state"] != "prepared":
            continue
        archive = journal.parent
        rows = read_json(archive / "registry-rows.json")
        for row in rows["experiments"]:
            original = settings.experiments_root / row["experiment_id"]
            saved = archive / "experiments" / row["experiment_id"]
            if original.exists() == saved.exists():
                raise RuntimeError(f"中断恢复目录状态冲突，请核对 {archive}")
            if saved.exists():
                saved.rename(original)
        with registry._connect() as db:
            for table in ["experiments", "runs", "factor_instances"]:
                for row in rows[table]:
                    db.execute(
                        f"INSERT OR REPLACE INTO {table} ({','.join(row)}) "
                        f"VALUES ({','.join('?' for _ in row)})",
                        list(row.values()),
                    )
            db.commit()
        registry._write_factor_indexes()
        write_json(journal, {"state": "recovered"})


def remove_experiments(settings, registry, experiment_ids):
    """在独占提交锁内清理指定实验；失败时恢复目录、索引行及因子文件投影。"""
    ids = list(experiment_ids)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("须明确列出非空且不重复的实验身份")
    with file_lock(registry.run_lock_path):
        _recover_removals(settings, registry)
        with registry._connect() as db:
            marks = ",".join("?" for _ in ids)
            rows = {
                table: [
                    dict(r)
                    for r in db.execute(
                        f"SELECT * FROM {table} WHERE experiment_id IN ({marks})", ids
                    )
                ]
                for table in ["experiments", "runs", "factor_instances"]
            }
            if {r["experiment_id"] for r in rows["experiments"]} != set(ids):
                raise ValueError("清理列表包含不存在的实验")
            if any(r["status"] in {"pending", "running"} for r in rows["runs"]):
                raise ValueError("实验含待执行或运行中任务，不能清理")
            _protect_references(
                settings, set(ids), {row["run_id"] for row in rows["runs"]}
            )
            paths = []
            manifest = []
            for row in rows["experiments"]:
                path = Path(row["path"]).resolve()
                if (
                    path != settings.experiments_root.resolve() / row["experiment_id"]
                    or read_yaml(path / "experiment.yaml")["experiment_id"]
                    != row["experiment_id"]
                ):
                    raise ValueError("实验索引与冻结目录身份不一致")
                paths.append(path)
                for file in sorted(path.rglob("*")):
                    if file.is_symlink():
                        manifest.append(
                            {
                                "path": str(
                                    file.relative_to(settings.experiments_root)
                                ),
                                "symlink": str(file.readlink()),
                            }
                        )
                    elif file.is_file():
                        manifest.append(
                            {
                                "path": str(
                                    file.relative_to(settings.experiments_root)
                                ),
                                "bytes": file.stat().st_size,
                                "sha256": sha256_file(file),
                            }
                        )
            archive = (
                settings.storage_root
                / "archives/experiments"
                / (
                    "removal-"
                    + datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
                    + "-"
                    + uuid4().hex[:8]
                )
            )
            archive.mkdir(parents=True)
            write_json(archive / "registry-rows.json", rows)
            write_json(
                archive / "manifest.json",
                {
                    "experiment_ids": ids,
                    "original_root": str(settings.experiments_root),
                    "files": manifest,
                },
            )
            projections = {
                p: p.read_bytes() for p in settings.factors_root.glob("*/*/index.json")
            }
            write_json(archive / "journal.json", {"state": "prepared"})
            moved = []
            try:
                db.execute("BEGIN IMMEDIATE")
                for path in paths:
                    destination = archive / "experiments" / path.name
                    destination.parent.mkdir(exist_ok=True)
                    path.rename(destination)
                    moved.append((path, destination))
                for table in ["factor_instances", "runs", "experiments"]:
                    db.execute(
                        f"DELETE FROM {table} WHERE experiment_id IN ({marks})", ids
                    )
                db.commit()
                registry._write_factor_indexes()
            except Exception:
                db.rollback()
                for path, destination in reversed(moved):
                    if destination.exists():
                        destination.rename(path)
                for table in ["experiments", "runs", "factor_instances"]:
                    for row in rows[table]:
                        columns = ",".join(row)
                        placeholders = ",".join("?" for _ in row)
                        db.execute(
                            f"INSERT OR REPLACE INTO {table} ({columns}) "
                            f"VALUES ({placeholders})",
                            list(row.values()),
                        )
                db.commit()
                for path in settings.factors_root.glob("*/*/index.json"):
                    if path not in projections:
                        path.unlink()
                for path, content in projections.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                write_json(archive / "journal.json", {"state": "rolled_back"})
                raise
            receipt = {
                "status": "removed",
                "experiment_ids": ids,
                "experiment_count": len(ids),
                "run_count": len(rows["runs"]),
                "archive_path": str(archive),
            }
            write_json(archive / "receipt.json", receipt)
            write_json(archive / "journal.json", {"state": "removed"})
            return receipt
