"""用临时工作区核验接入模板、离线配置读取和两类公开入口的隔离。"""

import json
import socket
import sys

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from qrs.api.app import create_app
from qrs.config import Settings
from qrs.data.pipelines.doctor import data_doctor
from qrs.data.query.access import access_guide
from qrs.io import write_yaml
from qrs.workspace import initialize_workspace
from qrs.workspace_git import git


@pytest.fixture
def local(tmp_path, monkeypatch):
    """隔离进程变量，禁止真实连接。"""

    def deny(*args, **kwargs):
        """任何联网或构造发送器的尝试都应中止测试。"""
        raise AssertionError("离线检查不得连接或发送")

    for item in access_guide().catalog:
        for key in item.keys:
            monkeypatch.delenv(key, raising=False)
    for key in (
        "APCA_API_KEY_ID",
        "ALPACA_SECRET_KEY",
        "APCA_API_SECRET_KEY",
        "QRS_ACCESS_MODE",
        "QRS_PUBLIC_SCOPE",
        "QRS_PUBLIC_WORKSPACE",
        "QRS_PROXY_CONFIG",
        "FEISHU_BOT_WEBHOOK",
        "QRS_IBKR_PAPER_ACCEPTED",
    ):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "sample"
    initialize_workspace(root)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr("qrs.notifications.build_worker", deny)
    monkeypatch.setattr(
        "qrs.data.transport.transport_policy.ProviderSession.__init__", deny
    )
    return Settings(tmp_path / "backend", root / "storage", workspace_root=root)


def test_new_template_and_private_proxy(local):
    """模板仅包含真正消费文件的键，实际代理和私有文件不会被首次提交。"""
    root = local.workspace_root
    example = root / ".env.example"
    keys = {
        key
        for item in access_guide().catalog
        if item.channel == "dotenv"
        for key in item.keys
    }
    assert dotenv_values(example) == dict.fromkeys(
        keys | {"FEISHU_BOT_WEBHOOK", "FEISHU_BOT_SECRET"}, ""
    )
    assert "QRS_IBKR_PAPER_CLIENT_ID" in example.read_text()
    for name in (".env", "configs/network/proxy.yaml"):
        assert not git(root, "check-ignore", name, check=False).returncode
    assert git(root, "ls-files", "configs/network/proxy.yaml.example").stdout.strip()
    local.env_path.write_text("FRED_API_KEY=preserved")
    with pytest.raises(FileExistsError):
        initialize_workspace(root)
    assert local.env_path.read_text() == "FRED_API_KEY=preserved"


def test_offline_fields_and_process_precedence(local, monkeypatch, caplog):
    """模拟字段不足、无效端点、仅进程配置及可选开关，不启动客户端。"""
    report = data_doctor(local)
    assert report["status"] == "ok" and not report["online_probes"]
    checks = report["access"]["checks"]
    assert checks["deribit"]["configuration"] == "not_required"
    assert checks["feishu"]["configuration"] == "disabled"
    assert checks["ibkr_flex"]["configuration"] == "unchecked"
    assert checks["alpaca"]["configuration"] == "missing"
    assert data_doctor(local, online=True)["online_probes"] == []
    local.env_path.write_text(
        "ALPACA_API_KEY=private-marker\nSEC_USER_AGENT=bad@\n"
        "QRS_IBKR_PAPER_HOST=private-marker\nQRS_MT5_BRIDGE_TOKEN=private-marker\n"
    )
    checks = access_guide(local).checks
    assert checks["alpaca"].configuration == "partial"
    assert checks["alpaca"].missing == ("ALPACA_API_SECRET",)
    assert checks["sec"].configuration == "invalid"
    assert (
        checks["alpaca_stream"].configuration
        == checks["ibkr"].configuration
        == checks["mt5_bridge"].configuration
        == "missing"
    )
    monkeypatch.setenv("SEC_USER_AGENT", "Research private-marker@example.org")
    monkeypatch.setenv("ALPACA_API_SECRET", "private-marker")
    monkeypatch.setenv("ALPACA_API_ENDPOINT", "https://private-marker.invalid/v2")
    assert access_guide(local).checks["alpaca_assets"].configuration == "invalid"
    monkeypatch.setenv("ALPACA_API_ENDPOINT", "https://paper-api.alpaca.markets/v2")
    monkeypatch.setenv("APCA_API_KEY_ID", "private-marker")
    for key, value in zip(
        ("HOST", "PORT", "CLIENT_ID", "ACCOUNT"),
        ("localhost", "bad", "12", "DUFIXTURE"),
        strict=True,
    ):
        monkeypatch.setenv("QRS_IBKR_PAPER_" + key, value)
    monkeypatch.setenv("QRS_MT5_BRIDGE_TOKEN", "short")
    checks = access_guide(local).checks
    assert (
        checks["ibkr"].configuration == checks["mt5_bridge"].configuration == "invalid"
    )
    monkeypatch.setenv("QRS_IBKR_PAPER_PORT", "4002")
    monkeypatch.setenv("QRS_MT5_BRIDGE_TOKEN", "private-marker" * 3)
    report = data_doctor(local)
    for purpose in (
        "alpaca",
        "alpaca_stream",
        "alpaca_assets",
        "ibkr",
        "sec",
        "mt5_bridge",
    ):
        assert report["access"]["checks"][purpose]["configuration"] == "configured"
        assert report["access"]["checks"][purpose]["connectivity"] == "unchecked"
    assert not report["online_probes"]
    assert "private-marker" not in json.dumps(report) + caplog.text
    monkeypatch.setenv("ALPACA_API_KEY", "")
    assert access_guide(local).checks["alpaca"].missing == ("ALPACA_API_KEY",)


def test_notification_channel_references(local, monkeypatch):
    """飞书只按真实渠道检查必填地址，缺少可选签名不算失败。"""
    directory = local.config_root / "notifications"
    write_yaml(directory / "settings.yaml", {"enabled": True})
    assert access_guide(local).checks["feishu"].configuration == "missing"
    monkeypatch.setenv("FEISHU_BOT_WEBHOOK", "invalid")
    assert access_guide(local).checks["feishu"].configuration == "invalid"
    monkeypatch.setenv(
        "FEISHU_BOT_WEBHOOK", "https://open.feishu.cn/open-apis/bot/v2/hook/fixture"
    )
    assert access_guide(local).checks["feishu"].configuration == "configured"
    path = directory / "channels.yaml"
    path.write_text(
        path.read_text().replace("FEISHU_BOT_WEBHOOK", "CUSTOM_TEST_WEBHOOK")
    )
    assert access_guide(local).checks["feishu"].configuration == "missing"
    path.write_text("channels: [")
    assert access_guide(local).checks["feishu"].configuration == "invalid"
    assert not (local.storage_root / "notifications.db").exists()


@pytest.mark.parametrize("shared", [True, False])
def test_public_catalog_is_invariant(local, monkeypatch, shared):
    """本机与公开可交错访问，公开两种模式均不能读取本机状态或旧查询。"""
    if shared:
        monkeypatch.setenv("QRS_PUBLIC_SCOPE", "workspace")
    else:
        monkeypatch.setenv("QRS_ACCESS_MODE", "public_readonly")
    headers = {"x-quant-reader": "public"} if shared else {}
    expected = access_guide().model_dump(mode="json", exclude_none=True)
    with TestClient(create_app(local)) as client:
        public = client.get("/api/data-access", headers=headers)
        assert public.status_code == 200 and public.json() == expected
        status = client.get("/api/data-status?symbol=AAPL", headers=headers)
        assert status.status_code == 200
        assert status.json() == {"access": expected}
        assert "no-store" in status.headers["cache-control"]
        assert (
            "checks" not in public.json()
            and "no-store" in public.headers["cache-control"]
        )
        for marker in ("privateAlpha", "privateBravo"):
            local.env_path.write_text("ALPACA_API_KEY=" + marker + "\n")
            write_yaml(
                local.config_root / "network/proxy.yaml",
                {
                    "enabled": True,
                    "profiles": {marker: {"proxy_url": "http://private.invalid:8222"}},
                },
            )
            if shared:
                reply = client.get("/api/data-access")
                assert reply.json() == data_doctor(local)["access"]
                assert reply.json()["checks"]["alpaca"]["configuration"] == "partial"
                assert "no-store" in reply.headers["cache-control"]
                assert all(
                    term not in reply.text
                    for term in [marker, "private.invalid", str(local.workspace_root)]
                )
            assert (
                client.get("/api/data-access", headers=headers).content
                == public.content
            )
        local.env_path.unlink()
        monkeypatch.setattr(
            "qrs.data.query.access.credentials",
            lambda _: pytest.fail("公开入口读了本机配置"),
        )
        assert client.get("/api/data-access", headers=headers).content == public.content
        assert client.get("/api/data-status", headers=headers).json() == {
            "access": expected
        }
        for path in (
            "data-health",
            "data-catalog",
            "data-feeds",
            "data-pipelines",
            "sources",
            "datasets",
            "universes",
        ):
            assert client.get("/api/" + path, headers=headers).status_code == 404
        assert (
            client.post("/api/data-access", headers=headers, json={}).status_code == 403
        )


def test_published_purposes_follow_builtin_contracts():
    """按供应商实际支持的频率展示，代理标记只表示可按源配置。"""
    items = {item.purpose: item for item in access_guide().catalog}
    assert set(items["alpaca"].frequencies) == {"1d", "1m"}
    assert set(items["binance"].frequencies) == {"4h", "1d", "1h", "event"}
    assert items["deribit"].frequencies == ("snapshot",)
    assert items["alpaca_assets"].proxy_policy
    assert not items["alpaca_stream"].proxy_policy
    assert not items["mt5_import"].keys
    assert not access_guide().checks


def test_package_check_only_inspects_module_paths(tmp_path, monkeypatch):
    """只按可见的顶层模块报告缺失项，不执行模块代码。"""
    from qrs.data.query.access import _check

    item = next(item for item in access_guide().catalog if item.purpose == "ibkr")
    (tmp_path / "ibapi.py").write_text("raise AssertionError('不可导入')")
    for key in item.keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    assert _check(item, {}).missing_packages == ("vnpy", "vnpy_ib")


def test_unreadable_settings_are_not_reported_as_complete(local, caplog):
    """不可解析的私有配置只返回无效标记，不回显异常或篡改文件。"""
    local.env_path.write_bytes(b"ALPACA_API_KEY=private-marker\xff")
    report = data_doctor(local)
    assert report["access"]["checks"]["alpaca"]["configuration"] == "invalid"
    assert report["credentials"]["ALPACA_API_KEY"] == "missing"
    assert "private-marker" not in json.dumps(report) + caplog.text
    assert local.env_path.read_bytes().endswith(b"\xff")


def test_status_offline_revisions_and_conflict(local, monkeypatch):
    """从空工作区、不同覆盖的两个版本到修订冲突，命令和本机接口必须一致。"""
    import pandas as pd
    from typer.testing import CliRunner

    from qrs.cli.app import app
    from qrs.data.assets.feed_merge import HistoricalRevisionConflict, merge_feed
    from qrs.data.assets.feeds import get_feed
    from qrs.data.query.data_status import data_status

    monkeypatch.setenv("QRS_WORKSPACE", str(local.workspace_root))
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(local.storage_root))
    runner = CliRunner()
    before = local.registry_path.exists()
    empty = runner.invoke(app, ["data", "status", "--json"])
    assert empty.exit_code == 0, empty.output
    info = json.loads(empty.stdout)
    assert info["available"] == info["issues"] == info["universes"] == []
    assert "symbol_matches" not in info
    assert local.registry_path.exists() == before
    assert not (local.storage_root / "data_ops.db").exists()
    feed = get_feed("massive.us_security_master.1d")
    batch = pd.DataFrame(
        {
            "symbol": ["AAPL", "AAPLX"],
            "timestamp": pd.to_datetime(
                ["2026-12-08T05:00:00Z", "2026-12-09T05:00:00Z"]
            ),
            "available_at": pd.to_datetime(
                ["2026-12-08T23:00:00Z", "2026-12-09T23:00:00Z"]
            ),
            "active": [True, True],
        }
    )

    def publish(frame):
        """走正式校验，确保测试使用真实合并日志。"""
        return merge_feed(
            local, feed.feed_id, frame, feed.contract(), eligibility="research"
        )

    first = publish(batch.iloc[:1])
    second = publish(batch.iloc[1:])
    assert data_status(local, "AAP").symbol_matches == []
    with pytest.raises(HistoricalRevisionConflict):
        publish(batch.iloc[:1].assign(active=False))
    local.env_path.write_text("ALPACA_API_KEY=privateMarker\n")
    result = runner.invoke(app, ["data", "status", "--symbol", "AAPL", "--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert len(body["available"]) == 1
    assert body["available"][0]["status"] == "conflict"
    assert body["available"][0]["end_exclusive"] == "2026-12-10"
    assert [v["revision"] for v in body["symbol_matches"]] == [
        second["revision"],
        first["revision"],
    ]
    assert all(v["end_exclusive"] == "2026-12-09" for v in body["symbol_matches"])
    assert {v["code"] for v in body["issues"]} == {"HISTORICAL_REVISION_CONFLICT"}
    with TestClient(create_app(local)) as client:
        response = client.get("/api/data-status?symbol=AAPL")
        assert response.status_code == 200
        for key in ("issues", "available", "symbol_matches", "universes"):
            assert body[key] == response.json()[key]
        assert body["access"]["checks"] == response.json()["access"]["checks"]
        assert "privateMarker" not in result.stdout + response.text
        assert str(local.storage_root) not in result.stdout + response.text
        detail = client.get(f"/api/data-feeds/{feed.feed_id}").json()
        assert detail["validation"]["contract"] == feed.feed_id
        assert len(detail["validation"]["digest"]) == 64
    publish(batch.iloc[:1])
    assert data_status(local).issues == []


def test_status_scheduled_failure_and_heartbeat(local):
    """定时任务按源归类，缺失的调度心跳和未发布资产分别报告。"""
    from qrs.data.assets.feeds import get_feed
    from qrs.data.pipelines.ops_store import DataOpsStore, timestamp
    from qrs.data.query.data_status import data_status

    store = DataOpsStore(local)
    feed = get_feed("benchmark.global_core.1d")
    key = "benchmark_library:example"
    store.configure(
        {
            "pipeline_id": "benchmark",
            "dataset_key": key,
            "label": "基准",
            "kind": "benchmark",
            "calendar": "24/7",
            "source_id": "yahoo_finance",
            "schedule_rule": feed.schedule,
            "enabled": True,
        }
    )
    store.record_run_start(
        "planned",
        key,
        pipeline_id="benchmark",
        source_id="yahoo_finance",
        trigger="scheduled",
        target_date="2026-12-08",
    )
    store.record_run_failure(
        "planned",
        "AUTH_ERROR",
        "private-config-marker",
        evidence_path=None,
        next_retry_at=None,
    )
    report = data_status(local)
    assert not report.available
    assert [v.feed_id for v in report.unpublished if v.update_failed] == [feed.feed_id]
    assert {(i.feed_id, i.code) for i in report.issues} == {
        ("scheduler", "SCHEDULER_HEARTBEAT_STALE"),
        (feed.feed_id, "FEED_NEVER_PUBLISHED"),
        (feed.feed_id, "AUTH_ERROR"),
    }
    assert "private-config-marker" not in report.model_dump_json()
    import os

    store.heartbeat(os.getpid(), timestamp())
    assert all(i.feed_id != "scheduler" for i in data_status(local).issues)
