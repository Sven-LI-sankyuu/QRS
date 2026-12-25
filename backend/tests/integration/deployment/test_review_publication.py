"""用独立观察验证发布前索引、固定版本、局部损坏和维护进程的非阻塞准备。"""

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment
from qrs.deployment.observation.observation_history import append_history
from qrs.deployment.observation.review_index import (
    build_review_index,
    read_review_index,
    ready_revision,
)
from qrs.deployment.query.deployment_history import DeploymentHistoryQuery
from qrs.deployment.query.market_review import deployment_review_source
from qrs.io import sha256_file, write_json
from qrs.strategy.query.market_review import comparison_capabilities, review_prices


def publish_view(settings, view):
    """只写隔离样本的正式观察文件，原始历史独立保存。"""
    root = settings.storage_root / "deployment_views/demo"
    generation = f"{view['revision']:032x}"
    target = root / "generations" / generation
    write_json(target / "view.json", view)
    manifest = dict(
        generation=generation, files={"view.json": sha256_file(target / "view.json")}
    )
    write_json(target / "manifest.json", manifest)
    write_json(root / "latest.json", manifest)


def minute(sequence, symbol="A", value=100):
    """记录真实半开分钟及其逐级获知时刻。"""
    left = f"2024-01-10T14:{29 + sequence:02}:00Z"
    right = f"2024-01-10T14:{30 + sequence:02}:00Z"
    available = right.replace("00Z", "02Z")
    recorded = right.replace("00Z", "03Z")
    return dict(
        row_key=f"{symbol}:{sequence}",
        source_sequence=sequence,
        source_run_id="journal:sample",
        source_digest=str(sequence) * 64,
        kind="consumed_bars",
        journal_id="sample",
        recorded_at=recorded,
        observed_at=recorded,
        at=recorded,
        payload=dict(
            input_version=str(sequence) * 64,
            available_at=available,
            bars=[
                dict(
                    instrument_id=symbol + ".SMART",
                    provider="ibkr",
                    feed="realtime",
                    coverage="full",
                    started_at=left,
                    ended_at=right,
                    received_at=right.replace("00Z", "01Z"),
                    open=value,
                    high=value + 2,
                    low=value - 2,
                    close=value + 1,
                    volume=100,
                    turnover=10000,
                )
            ],
        ),
    )


def sample(tmp_path, *, cutoff="2024-01-10T15:00:00Z"):
    """建立正式登记、原始分区和固定观察，不依赖个人账户或行情。"""
    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    instance = Deployment(
        deployment_id="demo",
        name="公开样本",
        strategy_id="sample",
        environment="paper",
        account_digest="a" * 20,
        currency="USD",
        started_at=datetime.fromisoformat("2024-01-10T14:00:00Z"),
        baseline_at=datetime.fromisoformat("2024-01-10T14:00:00Z"),
    )
    directory = settings.storage_root / "deployments/demo"
    write_json(directory / "deployment.json", instance.model_dump(mode="json"))
    write_json(directory / "control.json", dict(state="paused"))
    view = dict(
        deployment_id="demo",
        instance=instance.model_dump(mode="json"),
        revision=1,
        generated_at=cutoff,
        execution_view=dict(observation_source="broker"),
        source_watermarks={"journal:sample": dict(sequence=2, digest="a" * 64)},
        snapshot_digests=[],
        review_symbols=["A", "B"],
        activity_scope="portfolio",
        statement_sources=[],
    )
    rows = [minute(1), minute(2)]
    for sequence, row in enumerate(rows, 1):
        row["payload"]["bars"].extend(
            minute(sequence, "B", 199 + sequence)["payload"]["bars"]
        )

    append_history(
        settings.storage_root
        / "deployment_views/demo/history/2024-01-10/events.parquet",
        rows,
    )
    publish_view(settings, view)
    return settings, view, DeploymentHistoryQuery(settings)


def test_index_read_uses_published_results_without_replaying_history(
    tmp_path, monkeypatch
):
    """首次网页读取能力、共同比较和价格均不解码交易原件或重新验证分钟模型。"""
    settings, view, query = sample(tmp_path)
    with pytest.raises(FileNotFoundError, match="缺少复盘索引"):
        deployment_review_source(query, "demo", 1)
    build_review_index(query, "demo", view)

    def forbidden(*args, **kwargs):
        """已发布结果不得在查询阶段重新编译。"""
        raise AssertionError("unexpected source replay")

    monkeypatch.setattr(query, "_select_history", forbidden)
    monkeypatch.setattr(
        "qrs.deployment.observation.review_source._consumed_minutes", forbidden
    )
    caps, source, _ = deployment_review_source(query, "demo", 1)
    assert caps.symbols == ["A", "B"]
    assert caps.native_interval == "1m" and caps.default_interval == "1d"
    basis = comparison_capabilities(
        settings, caps, source, '["A","B"]', "1m", None, None
    )
    assert basis.common_observation == "2024-01-10T14:31:02+00:00"
    result = review_prices(settings, source, "A", "1m")
    assert [row["close"] for row in result["prices"]] == [101, 101]
    assert query.activity("demo", 1, fills_only=True).items == []


def test_same_market_inputs_reuse_objects_and_choose_ready_revision(
    tmp_path, monkeypatch
):
    """账户观察可先推进，复盘继续明确引用已完成版本，相同市场证据直接复用。"""
    settings, view, query = sample(tmp_path)
    first = build_review_index(query, "demo", view)
    newer = deepcopy(view)
    newer.update(revision=2, generated_at="2024-01-10T15:01:00Z")
    publish_view(settings, newer)
    assert ready_revision(settings, "demo", newer) == 1

    def forbidden(*args, **kwargs):
        """相同来源水位不能重复核对完整行情。"""
        raise AssertionError("unchanged prices compiled again")

    monkeypatch.setattr(
        "qrs.deployment.observation.review_index._review_evidence", forbidden
    )
    second = build_review_index(query, "demo", newer)
    assert second["prices"] == first["prices"] and second["fills"] == first["fills"]
    assert ready_revision(settings, "demo", newer) == 2
    assert ready_revision(settings, "demo", view) == 1
    assert deployment_review_source(query, "demo", 1)[0].revision == "1"


def test_publication_failure_does_not_expose_partial_index(tmp_path, monkeypatch):
    """半途失败不产生可复盘指针；重试使用同一观察，账户原件保持不变。"""
    settings, view, query = sample(tmp_path)
    import qrs.deployment.observation.review_index as index

    original = index._save_prices
    before = sha256_file(query.root / "demo/latest.json")
    calls = []

    def fail(root, value):
        """在第一只证券保存后模拟发布中断。"""
        result = original(root, value)
        calls.append(result)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(index, "_save_prices", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        build_review_index(query, "demo", view)
    assert ready_revision(settings, "demo", view) is None
    assert sha256_file(query.root / "demo/latest.json") == before and calls
    monkeypatch.setattr(index, "_save_prices", original)
    assert build_review_index(query, "demo", view)["revision"] == 1


def test_warm_symbol_read_rejects_corrupt_object_and_keeps_other_symbol(tmp_path):
    """预热后损坏 A 的文件须拒绝 A，B 的独立发布对象仍能读取。"""
    settings, view, query = sample(tmp_path)
    build_review_index(query, "demo", view)
    _, source, _ = deployment_review_source(query, "demo", 1)
    assert review_prices(settings, source, "A", "1m")["prices"]
    root, manifest = read_review_index(settings, "demo", view)
    path = root / manifest["prices"]["A"]["parts"][0]["file"]
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="SHA-256"):
        review_prices(settings, source, "A", "1m")
    assert review_prices(settings, source, "B", "1m")["prices"][0]["close"] == 201


def test_time_barrier_is_recompiled_when_same_watermark_becomes_visible(tmp_path):
    """观察截止前取得的未来记录保持不可见，跨过时刻后不能沿用原先空索引。"""
    settings, view, query = sample(tmp_path, cutoff="2024-01-10T14:30:00Z")
    assert not build_review_index(query, "demo", view)["capabilities"]["available"]
    newer = deepcopy(view)
    newer.update(revision=2, generated_at="2024-01-10T15:00:00Z")
    publish_view(settings, newer)
    assert build_review_index(query, "demo", newer)["capabilities"]["available"]


def test_maintenance_starts_child_and_never_builds_in_tick(tmp_path, monkeypatch):
    """维护轮询只启动独立准备进程，等待期间继续返回，交易发布无需等待。"""
    from qrs.deployment.observation.review_schedule import ReviewSchedule

    settings, _, _ = sample(tmp_path)
    calls = []
    child = SimpleNamespace(pid=12345, poll=lambda: None)

    def start(command, **options):
        """记录子任务参数，禁止单测运行实际子进程。"""
        calls.append((command, options))
        return child

    monkeypatch.setattr(
        "qrs.deployment.observation.review_schedule.subprocess.Popen", start
    )
    schedule = ReviewSchedule(settings)
    try:
        assert schedule.tick() and schedule.tick()
        assert len(calls) == 1
        assert "build-review-index" in calls[0][0]
        assert calls[0][1]["env"]["QRS_STORAGE_ROOT"] == str(settings.storage_root)
    finally:
        schedule.child = None
        schedule.close()


def test_maintenance_worker_builds_index_in_real_process(tmp_path, monkeypatch):
    """真正执行维护子任务，核对安装入口、退出码与索引内容。"""
    import qrs
    from qrs.deployment.observation.review_schedule import ReviewSchedule

    settings, view, _ = sample(tmp_path)
    write_json(tmp_path / "qrs-workspace.json", dict(schema_version="1.0"))
    monkeypatch.setenv("PYTHONPATH", str(Path(qrs.__file__).parent.parent))
    schedule = ReviewSchedule(settings)
    try:
        assert schedule.tick()
        assert schedule.child.wait(timeout=30) == 0, (
            settings.storage_root / "deployment_views/demo/review/build.log"
        ).read_text()
        schedule.tick()
        manifest = read_review_index(settings, "demo", view)[1]
        assert set(manifest["prices"]) == {"A", "B"}
        assert ready_revision(settings, "demo", view) == 1
    finally:
        schedule.close()


def test_new_minute_keeps_unrelated_symbol_objects(tmp_path):
    """追加 A 的新分钟只更换 A，B 的已验证历史和走势不重新生成。"""
    settings, view, query = sample(tmp_path)
    first = build_review_index(query, "demo", view)
    append_history(
        query.root / "demo/history/2024-01-10/events.parquet", [minute(3, value=102)]
    )
    newer = deepcopy(view)
    newer.update(revision=2, generated_at="2024-01-10T15:01:00Z")
    newer["source_watermarks"]["journal:sample"]["sequence"] = 3
    publish_view(settings, newer)
    second = build_review_index(query, "demo", newer)
    assert second["prices"]["B"] == first["prices"]["B"]
    assert second["prices"]["A"] != first["prices"]["A"]
    _, source, _ = deployment_review_source(query, "demo", 2)
    assert review_prices(settings, source, "A", "1m")["prices"][-1]["close"] == 103


def test_indexed_candles_keep_window_and_incomplete_bucket(tmp_path):
    """窗口 K 线使用相同的已消费证据，五分钟缺柱不产生完整行情。"""
    from qrs.deployment.query.market_review import deployment_review_candles

    settings, view, query = sample(tmp_path)
    build_review_index(query, "demo", view)
    result = deployment_review_candles(
        query, "demo", 1, instrument_id="A", interval="1m", limit=2000
    )
    assert [row.close for row in result.bars] == [101, 101]
    result = deployment_review_candles(
        query, "demo", 1, instrument_id="A", interval="5m", limit=2000
    )
    assert result.bars == [] and result.incomplete_buckets > 0


def test_index_reader_rechecks_current_external_source_permission(
    tmp_path, monkeypatch
):
    """外部行情版本的当前许可不能因索引或内存已经预热而省略。"""
    from qrs.deployment.observation.observation_history import read_history

    settings, view, query = sample(tmp_path)
    path = query.root / "demo/history/2024-01-10/events.parquet"
    row = read_history(path)[0]
    bar = row["payload"]["bars"][0]
    row["payload"] = dict(
        input_version="demo.us_equity.1m.raw@0123456789abcdef",
        available_at=row["payload"]["available_at"],
        bars={
            "A": {
                field: bar[field]
                for field in ["open", "high", "low", "close", "volume"]
            }
        },
        source_bars=[
            dict(
                symbol="A",
                bar_start=bar["started_at"],
                bar_end=bar["ended_at"],
                **{
                    field: bar[field]
                    for field in ["open", "high", "low", "close", "volume"]
                },
            )
        ],
    )
    path.unlink()
    append_history(path, [row])
    contract = SimpleNamespace(
        data_kind="equity_bars",
        calendar="XNYS",
        timezone="America/New_York",
        frequency="1m",
        price_adjustment="none",
        currency="USD",
    )
    monkeypatch.setattr(
        "qrs.deployment.observation.review_source.frozen_feed_contract",
        lambda *args, **kwargs: (contract, {}),
    )
    build_review_index(query, "demo", view)
    allowed = True
    checked = []

    def access(*args, **kwargs):
        """模拟正式来源许可改变，仍使用原索引和查询对象。"""
        checked.append(args)
        if not allowed:
            raise PermissionError("read revoked")
        return contract, {}

    monkeypatch.setattr(
        "qrs.deployment.query.review_index.frozen_feed_contract", access
    )
    assert deployment_review_source(query, "demo", 1)[0].available
    allowed = False
    with pytest.raises(PermissionError, match="read revoked"):
        deployment_review_source(query, "demo", 1)
    assert len(checked) == 2


def test_cli_compiles_without_holding_observation_publication_lock(
    tmp_path, monkeypatch
):
    """耗时编译期间账户观察仍能取得发布锁，构建标记只保留对应目录。"""
    import fcntl
    import json

    import typer
    from typer.testing import CliRunner

    import qrs.deployment.observation.review_index as index
    from qrs.cli.deployments import register_commands

    settings, _, query = sample(tmp_path)
    original = index.build_review_index
    inspected = []

    def compile(reader, identity, view, **options):
        """在编译开始时实际尝试独占观察锁，避免测试只检查函数调用顺序。"""
        with (query.root / "demo/generation.lock").open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        marker = json.loads((query.root / "demo/review/building.json").read_text())
        inspected.append(marker["generation"])
        return original(reader, identity, view, **options)

    monkeypatch.setattr("qrs.cli.deployments.get_settings", lambda: settings)
    monkeypatch.setattr(index, "build_review_index", compile)
    cli = typer.Typer()
    register_commands(cli)
    result = CliRunner().invoke(cli, ["build-review-index", "demo"])
    assert result.exit_code == 0, result.output
    assert inspected == [f"{1:032x}"]
    assert not (query.root / "demo/review/building.json").exists()


def test_full_and_partial_windows_keep_exact_time_contract(tmp_path):
    """显式完整窗口复用发布走势；局部窗口仍按原生柱开盘边界裁剪。"""
    settings, view, query = sample(tmp_path)
    build_review_index(query, "demo", view)
    caps, source, _ = deployment_review_source(query, "demo", 1)
    full = review_prices(settings, source, "A", "1m")
    assert (
        review_prices(
            settings, source, "A", "1m", "2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"
        )
        == full
    )
    assert (
        len(
            review_prices(
                settings,
                source,
                "A",
                "1m",
                "2024-01-10T14:31:00Z",
                "2024-01-10T14:32:00Z",
            )["prices"]
        )
        == 1
    )
    first = comparison_capabilities(
        settings, caps, source, '["A","B"]', "1m", None, None
    )
    explicit = comparison_capabilities(
        settings,
        caps,
        source,
        '["A","B"]',
        "1m",
        "2024-01-01T00:00:00Z",
        "2024-02-01T00:00:00Z",
    )
    assert first == explicit
    with pytest.raises(ValueError, match="须带时区"):
        review_prices(settings, source, "A", "1m", "2024-01-01", "2024-02-01")


def test_current_end_boundary_requires_new_index(tmp_path):
    """结束部署收窄业务边界后，原先完整索引不能带出结束后的分钟。"""
    settings, view, query = sample(tmp_path)
    build_review_index(query, "demo", view)
    write_json(
        settings.storage_root / "deployments/demo/control.json",
        dict(state="ended", updated_at="2024-01-10T14:31:30Z"),
    )
    with pytest.raises(FileNotFoundError, match="缺少复盘索引"):
        deployment_review_source(query, "demo", 1)
    build_review_index(query, "demo", view)
    _, source, _ = deployment_review_source(query, "demo", 1)
    assert len(review_prices(settings, source, "A", "1m")["prices"]) == 1


def test_boundary_change_during_compilation_cannot_publish_ready(tmp_path, monkeypatch):
    """编译中途结束部署时不能把先前较宽范围签成当前边界的成功结果。"""
    settings, view, query = sample(tmp_path)
    import qrs.deployment.observation.review_index as index

    save = index._save_prices

    def end(root, value):
        """在证据读取后收窄当前业务区间。"""
        result = save(root, value)
        write_json(
            settings.storage_root / "deployments/demo/control.json",
            dict(state="ended", updated_at="2024-01-10T14:31:30Z"),
        )
        return result

    monkeypatch.setattr(index, "_save_prices", end)
    with pytest.raises(ValueError, match="准备期间部署边界变化"):
        build_review_index(query, "demo", view)
    assert ready_revision(settings, "demo", view) is None


def test_late_review_retains_exact_inputs_and_never_rewinds(tmp_path):
    """模拟旧发布者清理展示代，旧任务完成后仍可读准确输入且不得覆盖新代。"""
    import shutil

    from qrs.deployment.observation.review_index import generation_name, publish_ready
    from qrs.io import read_json

    settings, view, query = sample(tmp_path)
    root = settings.storage_root / "deployment_views/demo"
    old = generation_name(query, "demo", view)
    newer = deepcopy(view)
    newer.update(revision=2, generated_at="2024-01-10T15:01:00Z")
    publish_view(settings, newer)
    shutil.rmtree(root / "generations" / old)
    manifest = build_review_index(query, "demo", view, generation=old)
    assert ready_revision(settings, "demo", newer) == 1
    assert query.published("demo", 1) == view
    assert deployment_review_source(query, "demo", 1)[2] == view
    build_review_index(query, "demo", newer)
    publish_ready(query, "demo", view, manifest, generation=old)
    assert read_json(root / "review/latest.json")["revision"] == 2
    with pytest.raises(ValueError, match="不再保留"):
        query.published("demo", 1)
    # 已打开的复盘仍能核对同一原件，不能偷换为第二代，也不能借此放宽普通观察查询。
    for i in range(64):
        query._history.result(("review-index-object", i), dict)
    assert deployment_review_source(query, "demo", 1)[2] == view
    assert deployment_review_source(query, "demo", 2)[2] == newer


def test_market_daily_is_a_separate_bounded_read(tmp_path, monkeypatch):
    """按交易日排列修订过的市场日线。组合只读一次，截止后才可见的行情不进图。"""
    import pandas as pd

    from qrs.data.query import candles
    from qrs.deployment.query import review_index

    settings, view, query = sample(tmp_path, cutoff="2024-01-12T22:00:00Z")
    build_review_index(query, "demo", view)
    ref = "sample.us.1d.raw@0123456789abcdef"
    monkeypatch.setattr(review_index, "daily_market_reference", lambda *a, **kw: ref)
    contract = SimpleNamespace(
        frequency="1d",
        time_basis="bar_start",
        calendar="XNYS",
        timezone="America/New_York",
        data_kind="equity_bars",
        currency="USD",
        price_adjustment="raw",
    )
    calls = []

    def read(registry, feed, revision, *, symbols, **kwargs):
        """第一天的修订晚于第二天，第三天尚未发布。"""
        calls.append((feed, revision, symbols))
        return pd.DataFrame(
            [
                dict(
                    symbol=symbol,
                    open=10,
                    high=20,
                    low=8,
                    close=day,
                    volume=200,
                    timestamp=pd.Timestamp(f"2024-01-{day}T05:00Z"),
                    available_at=pd.Timestamp(f"2024-01-{available}T21:30Z"),
                )
                for day, available in [(10, 12), (11, 11), (12, 13)]
                for symbol in symbols
            ]
        )

    monkeypatch.setattr(
        candles,
        "frozen_feed_contract",
        lambda *a, **kw: (contract, {"fact_batches": True}),
    )
    monkeypatch.setattr(candles, "read_feed_frame", read)
    caps, source, _ = deployment_review_source(query, "demo", 1)
    result = comparison_capabilities(
        settings, caps, source, '["A","B"]', "1d", None, None
    )
    assert calls == [("sample.us.1d.raw", "0123456789abcdef", ["A", "B"])]
    assert result.daily_reference == ref and result.common_observation == "2024-01-10"
    assert [path.symbol for path in result.daily_paths] == ["A", "B"]
    for path in result.daily_paths:
        assert [p.date for p in path.prices] == ["2024-01-10", "2024-01-11"]
        assert path.prices[0].at > path.prices[1].at
        assert path.trade_note is None and path.trade_reason is None
    bars = query.candles("demo", 1, instrument_id="A", interval="1d").bars
    assert [b.close for b in bars] == [10, 11]
    assert review_prices(settings, source, "A", "1m")["prices"][0]["close"] == 101


def test_candle_filters_instrument_before_paginating(tmp_path, monkeypatch):
    """其他标的占满一页时，单股仍一次读到带路由后缀的成交。"""
    _, view, query = sample(tmp_path)
    build_review_index(query, "demo", view)
    calls = []

    def facts(*args):
        """目标成交排在全账户第二页，时间在第一根柱内。"""
        calls.append(1)
        return dict(
            evidence={"fills": {"state": "observed"}},
            rows=[
                dict(
                    event_id=str(i),
                    kind="fill",
                    instrument_id=symbol,
                    side="buy",
                    session_date="2024-01-10",
                    at="2024-01-10T14:30:20Z",
                )
                for i, symbol in enumerate(["B"] * 500 + ["A.SMART"])
            ],
        )

    monkeypatch.setattr(
        "qrs.deployment.observation.review_activity.activity_facts", facts
    )
    page = query.candles("demo", 1, instrument_id="A", interval="1m")
    assert calls == [1]
    assert page.activity.total == 1
    assert page.activity.points[0].buy_count == 1
    assert page.activity.points[0].preview[0].instrument_id == "A.SMART"


def test_account_periods_keep_real_endpoints():
    """同一时段保留最后一条实测，跨收盘和换日不混合，按开盘时间对齐小时桶。"""
    from qrs.deployment.query.market_review import _period_ends

    instance = SimpleNamespace(calendar="XNYS", timezone="America/New_York")
    stamps = [
        "2024-01-10T14:31:10Z",
        "2024-01-10T14:35:00Z",
        "2024-01-10T14:35:01Z",
        "2024-01-10T15:29:55Z",
        "2024-01-10T15:30:01Z",
        "2024-01-10T21:00:00Z",
        "2024-01-10T21:00:05Z",
        "2024-01-11T14:32:00Z",
    ]
    assert _period_ends(stamps, instance, "1d") == [6, 7]
    assert _period_ends(stamps, instance, "5m") == [1, 2, 3, 4, 5, 6, 7]
    assert _period_ends(stamps, instance, "1h") == [3, 4, 5, 6, 7]
    with pytest.raises(ValueError, match="周期无效"):
        _period_ends(stamps, instance, "2s")
