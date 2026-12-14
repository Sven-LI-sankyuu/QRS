"""合成退场版本验证目录隔离、逐项归档和原始引用。"""

import shutil

import pytest

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.io import sha256_file, write_json


def test_review_only_exact_archives(tmp_path, monkeypatch):
    """旧异常不影响新登记，重建仍报告，核销后原件不能变化。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    settings.ensure_directories()
    index = DataIndex(settings)

    def save(name, kind):
        """写入单个样本和质量身份。"""
        path = (
            settings.data_sources_root
            / "derived"
            / "datasets"
            / name
            / "revisions"
            / "v1"
        )
        manifest = dict(
            source_id="derived",
            dataset_id=name,
            revision="v1",
            created_at="2026-01-01T00:00:00Z",
            data_kind=kind,
        )
        write_json(path / "manifest.json", manifest)
        return path, manifest

    old, bad = save("old", "retired_fixture")
    with pytest.raises(ValueError):
        index.register_dataset(bad, "pending", old)
    with index._connect() as db:
        db.execute(
            "INSERT INTO datasets(source_id,dataset_id,revision,"
            "status,path,created_at) VALUES (?,?,?,?,?,?)",
            ("derived", "old", "v1", "pending", str(old), bad["created_at"]),
        )
    current, good = save("current", "equity_bars")
    index.register_dataset(good, "pending", current)
    with pytest.raises(ValueError, match="old"):
        index._scan_datasets()
    with pytest.raises(ValueError, match="old"):
        index.dataset_summaries()
    digest = sha256_file(old / "manifest.json")
    root = settings.storage_root / "archives" / "dataset-versions"
    copy = root / digest
    shutil.copytree(old, copy)
    identity = ["derived", "old", "v1"]
    receipt = copy / "archive-receipt.json"
    write_json(
        receipt,
        dict(
            identity=identity, kind="retired_fixture", files={"manifest.json": digest}
        ),
    )
    write_json(
        root / "reviewed.json",
        dict(
            versions=[
                dict(
                    identity=identity,
                    manifest=digest,
                    receipt=sha256_file(receipt),
                    original={},
                    copy={},
                )
            ]
        ),
    )
    assert len(index._scan_datasets()) == 2
    assert [r["dataset_id"] for r in index.dataset_summaries()] == ["current"]
    assert index.dataset_record(*identity)["path"] == str(old)
    write_json(copy / "manifest.json", good)
    with pytest.raises(ValueError, match="归档"):
        index.dataset_summaries()


def test_merge_after_interruption(tmp_path, monkeypatch):
    """索引落盘后中断可沿相同来源重试，返回该次标准源发布回执。"""
    from qrs.data.sources import feed_sources

    settings = Settings(tmp_path, tmp_path / "storage")
    settings.ensure_directories()
    index = DataIndex(settings)
    path = tmp_path / "data"
    manifest = dict(
        source_id="fixture",
        dataset_id="daily",
        revision="one",
        created_at="2026-01-01T00:00:00Z",
    )
    write_json(path / "manifest.json", manifest)
    calls = []

    def merge(*args, **kwargs):
        """首次中断，第二次完成。"""
        calls.append(args[1]["revision"])
        if len(calls) == 1:
            raise OSError("interrupted")
        return dict(feed_id="daily", revision="result")

    monkeypatch.setattr(feed_sources, "merge_registered_dataset", merge)
    with pytest.raises(OSError):
        index.register_dataset(manifest, "passed", path)
    assert index.register_dataset(manifest, "passed", path)["revision"] == "result"
    assert len(index.list_datasets()) == 1 and calls == ["one", "one"]


@pytest.mark.parametrize(
    "reused,waiting,finish",
    [(0, None, True), (0, "2026-01-01T10:00:00Z", False), (4, None, True)],
)
def test_pipeline_timing_survives_outcome(
    tmp_path, monkeypatch, reused, waiting, finish
):
    """计时按批汇总，等待或写入进度不能产生成功凭证。"""
    import json
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from qrs.data.pipelines import pipeline_worker
    from qrs.data.pipelines.ops_store import DataOpsStore
    from qrs.data.pipelines.timing import record_chunks, stage

    settings = Settings(tmp_path, tmp_path / "storage")
    store = DataOpsStore(settings)
    store.record_run_start(
        "one",
        "feed:sample",
        pipeline_id="sample",
        source_id="test",
        trigger="scheduled",
        target_date="2026-01-01",
        metadata=dict(planned_at="2026-01-01T10:00:00Z", waiting_since=waiting),
    )

    def work(settings, store, run_id, run):
        """复制本轮上下文，模拟两个并行批次和中途退出。"""

        def fetch():
            """每批单独累计请求阶段。"""
            with stage("http"):
                return 1

        with ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(copy_context().run, fetch) for _ in range(2)]
            assert sum(c.result() for c in calls) == 2
        record_chunks(6, 6 if finish else 2, reused)
        if finish:
            store.record_run_success(run_id, "receipt")
        return 0 if finish else 1

    monkeypatch.setattr(pipeline_worker, "_execute", work)
    assert pipeline_worker.execute_pipeline(settings, "one") == int(not finish)
    run = store.run("one")
    meta = json.loads(run["metadata_json"])
    assert meta["waiting_since"] == waiting
    report = meta["timing"]
    assert report["counts"]["http"] == 2 and report["counts"]["chunks_reused"] == reused
    assert report["counts"]["chunks_completed"] == (6 if finish else 2)
    assert report["elapsed_ms"] >= 0 and report["stage_ms"]["http"] >= 0
    assert run["published_revision"] == ("receipt" if finish else None)
