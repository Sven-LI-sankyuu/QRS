"""看盘配置与计算的离线验收。使用空目录与公开合成行情，不依赖实际研究代码。"""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
import yaml
from fastapi.testclient import TestClient

from qrs.api.app import create_app
from qrs.cli import watch_render
from qrs.config import Settings
from qrs.data.query.watch_layouts import Conflict, Layout, Layouts
from qrs.data.query.watch_previews import Inputs, Output, read_preview
from qrs.data.sources.watch_symbols import WatchBar, symbol
from qrs.io import write_json
from qrs.storage.locking import ResourceBusy


@pytest.fixture
def store(tmp_path):
    """配置和运行目录分别映射，准备有限公式。"""
    root = tmp_path / "ws"
    settings = Settings(root, root / "storage", root, tmp_path / "runtime")
    settings.ensure_directories()
    (root / "factors").mkdir()
    (root / "pyproject.toml").write_text("")
    (root / "uv.lock").write_text("")
    write_json(root / "qrs-workspace.json", dict(schema_version="1.0", entries={}))
    (root / "factors/example.py").write_text(
        '''"""公开测试用纯函数。"""
def watch_warmup(p):
    """使用两个样本。"""
    return 1

def watch_indicator(frame, p):
    """严格保留输入时钟。"""
    return {"mid": frame.close.rolling(2).mean()}
'''
    )
    return Layouts(settings)


def layout():
    """两格独立图层，仅右侧有预览声明。"""
    return Layout.model_validate(
        dict(
            layout_id="pair",
            name="Pair",
            grid=2,
            panes=[
                dict(
                    pane_id="a",
                    key="yahoo:AAPL",
                    interval="1d",
                    layers=[
                        dict(type="builtin", kind="BOLL", period=20, layer_id="boll")
                    ],
                ),
                dict(
                    pane_id="b",
                    key="spot:BTCUSDT",
                    interval="1m",
                    layers=[
                        dict(
                            type="workspace_indicator",
                            indicator_id="example",
                            layer_id="band",
                        )
                    ],
                ),
            ],
        )
    )


def test_files_and_conflicts(store):
    """读取无副作用，切换不改版本，手改、回滚和删除后不覆盖。"""
    assert not store.index() and store.active().sequence == 0
    assert len(store.watchlist()[0].groups) == 4 and not store.list_path.exists()
    pair, v1 = store.save(layout(), None, True)
    path = store.path("pair")
    original = path.read_bytes()
    assert store.active_path.parent.parent == store.settings.runtime_override
    assert store.save(layout(), v1)[1] == v1
    assert store.activate("pair").sequence == 1
    with pytest.raises(Conflict):
        store.delete("pair", v1)
    store.activate(None)
    assert path.read_bytes() == original
    pair.name = "New"
    _, v2 = store.save(pair, v1)
    with pytest.raises(Conflict):
        store.save(layout(), v1)
    path.write_bytes(original)
    with pytest.raises(Conflict):
        store.delete("pair", v2)
    path.write_text("broken: [")
    assert store.index()[0]["version"] is None
    with pytest.raises(yaml.YAMLError):
        store.save(layout(), v1)
    assert path.read_text() == "broken: ["
    path.write_bytes(original)
    store.delete("pair", v1)
    with pytest.raises(Conflict):
        store.save(pair, v1)


@pytest.mark.parametrize("scope", ["workspace", "published"])
def test_local_api(store, scope, monkeypatch):
    """两种公开身份均在访问配置前拒绝，静态路由和乐观写入有效。"""
    monkeypatch.setenv("QRS_PUBLIC_SCOPE", scope)
    with TestClient(create_app(store.settings)) as client:
        path = "/api/market-watch/"
        post = dict(layout=layout().model_dump(), version=None, activate=True)
        assert client.post(path + "layouts", json=post).status_code == 200
        assert client.post(path + "layouts", json=post).status_code == 409
        data = client.get(path + "layouts").json()
        assert data["selected"]["layout"]["layout_id"] == "pair"
        assert data["revisions"]["b:band"]
        favorites = client.get(path + "watchlist").json()
        assert favorites["version"] is None
        assert client.post(path + "watchlist", json=favorites).is_success
        assert client.post(path + "watchlist", json=favorites).status_code == 409
        post["layout"]["panes"][0]["key"] = "../../a"
        assert client.post(path + "layouts", json=post).status_code == 422
        assert not (store.settings.runtime_root / "market-watch-overlays").exists()
        client.headers["x-quant-reader"] = "public"
        for endpoint in ("layouts", "watchlist", "activate", "delete", "previews"):
            url = path + endpoint
            assert client.get(url).status_code == 403
            assert client.post(url, json={}).status_code == 403
        assert (
            client.get(path + "sessions?market=us").status_code != 403
            or scope == "published"
        )


def sample(store):
    """短序列包含一次明示缺口。"""
    item = symbol("spot:BTCUSDT")
    bars = [
        WatchBar(
            time=i * 60,
            end=(i + 1) * 60,
            open=i,
            high=i,
            low=i,
            close=i,
            volume=1,
            closed=True,
            gap=i == 5,
            event=None,
            received=0,
        )
        for i in (1, 2, 5, 6)
    ]
    path = store.settings.workspace_root / "bars.json"
    path.write_text(Inputs(item=item, interval="1m", bars=bars).model_dump_json())
    return path


def run(store, file, timeout=60):
    """刷新已声明的指标，无保存版本参数。"""
    return watch_render.render_indicator(
        store, "pair", 2, "example", None, None, None, file, timeout
    )


def test_worker_and_cache(store):
    """独立进程计算，预热、输入版本、损坏与源码变化分别核对。"""
    _, v = store.save(layout(), None)
    path = sample(store)
    run(store, path)
    args = store, "pair", "b", "band"
    assert store.show("pair")[1] == v
    result = read_preview(*args)["preview"]
    assert result.output.lines["mid"] == [None, 1.5, None, 5.5]
    directory = watch_render.location(*args)
    module = store.settings.workspace_root / "factors/example.py"
    code = module.read_text()
    module.write_text(code + "\n")
    assert read_preview(*args)["state"] == "stale"
    module.write_text(code)
    raw = json.loads((directory / "result.json").read_bytes())
    raw["inputs"]["bars"][-1]["volume"] = 99
    write_json(directory / "result.json", raw)
    assert read_preview(*args)["state"] == "failed"
    (directory / "result.json").unlink()
    assert read_preview(*args)["state"] == "pending"
    with (
        watch_render.capacity(store),
        watch_render.capacity(store),
        pytest.raises(ResourceBusy),
    ):
        run(store, path)


def test_replaced_and_obsolete_tasks(store, monkeypatch):
    """后发任务先完成，或者用户换了周期，旧计算均不能发布。"""
    store.save(layout(), None)
    started = Event()
    release = Event()
    path = sample(store)

    def compute(*args):
        """用事件控制完成顺序。"""
        slow = not started.is_set()
        started.set()
        if slow:
            assert release.wait(10)
        return Output(warmup=1, lines={"mid": [None, 1.5, None, 4 if slow else 5.5]})

    monkeypatch.setattr(watch_render, "calculate", compute)
    with ThreadPoolExecutor(max_workers=1) as pool:
        for replace in (True, False):
            started.clear()
            release.clear()
            task = pool.submit(run, store, path)
            assert started.wait(10)
            if replace:
                run(store, path)
            else:
                pair, v = store.show("pair")
                pair.panes[1].interval = "5m"
                store.save(pair, v)
            release.set()
            with pytest.raises(Conflict):
                task.result()
            result = read_preview(store, "pair", "b", "band")
            if replace:
                assert result["preview"].output.lines["mid"][-1] == 5.5
            else:
                assert result["state"] == "stale" and result["preview"] is None


@pytest.mark.parametrize("fault", ["raise", "timeout", "size", "time"])
def test_worker_failure_and_recovery(store, fault):
    """异常、超时、超大输出和错误时间键不得污染主图或布局。"""
    from subprocess import TimeoutExpired

    pair, v = store.save(layout(), None)
    path = sample(store)
    module = store.settings.workspace_root / "factors/example.py"
    code = module.read_text()
    bad = {
        "raise": "raise RuntimeError('test')",
        "timeout": "import time\ntime.sleep(10)",
        "size": "open('output.json','wb').write(b'x'*8000001)",
        "time": code.replace(
            "frame.close.rolling(2).mean()", "frame.close.reset_index(drop=True)"
        ),
    }
    module.write_text(bad[fault])
    with pytest.raises(TimeoutExpired if fault == "timeout" else ValueError):
        run(store, path, 1 if fault == "timeout" else 60)
    assert store.show("pair") == (pair, v)
    assert read_preview(store, "pair", "b", "band") == dict(
        state="failed", preview=None
    )


def test_inputs_and_target(store):
    """拒绝偏移时钟和未声明缺口，修改参数或删除图层使原目标失效。"""
    path = sample(store)
    raw = json.loads(path.read_bytes())
    raw["bars"][2]["gap"] = False
    with pytest.raises(ValueError, match="gap"):
        Inputs.model_validate(raw)
    shifted = json.loads(path.read_bytes())
    for bar in shifted["bars"]:
        bar["time"] += 1
        bar["end"] += 1
    with pytest.raises(ValueError, match="interval"):
        Inputs.model_validate(shifted)
    pair, v = store.save(layout(), None)
    run(store, path)
    pair.panes[1].layers[0].parameters = {"period": 3}
    pair, v = store.save(pair, v)
    assert read_preview(store, "pair", "b", "band")["state"] == "stale"
    pair.panes[1].layers = []
    store.save(pair, v)
    with pytest.raises(Conflict):
        read_preview(store, "pair", "b", "band")
