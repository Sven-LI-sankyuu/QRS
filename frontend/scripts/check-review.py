"""用生产构建和离线接口测试真实浏览器交互，所有网络请求限于本地文件与公开夹具。"""

import argparse
import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import expect, sync_playwright
from review_sample import DAYS, RUNTIME, benchmark, response

ORIGIN = "http://review.test"
PLOTS = "[data-testid=cockpit-matrix] [data-tradingview]"


def check(browser, args, name):
    """一页一个缓存，扣住迟到的行情与基准响应。"""
    page = browser.new_page(viewport=dict(width=1500, height=1150), locale="zh-CN")
    if name == "single":
        page.add_init_script("localStorage.setItem('qrs.chart-credit','off')")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    pending = {}
    calls = Counter()
    started = time.monotonic()

    def intercept(route):
        """只允许访问构建内的静态文件和当前样本。"""
        url = urlsplit(route.request.url)
        path = url.path
        if url.netloc != "review.test" or route.request.method != "GET":
            errors.append(route.request.method + " " + path)
            return route.abort()
        if not path.startswith("/api/"):
            file = (
                args.dist / (path.lstrip("/") if "." in path else "index.html")
            ).resolve()
            assert file.is_relative_to(args.dist)
            return route.fulfill(path=file)
        if path.startswith("/api/lineage/"):
            return route.fulfill(json=[])
        if path == "/api/runtime-config":
            return route.fulfill(json=RUNTIME)
        query = dict(parse_qsl(url.query))
        endpoint = path.split("/")[4:] or [""]
        key = endpoint[0]
        if key == "benchmarks":
            key = query.get("benchmark_id", "catalog")
            data = benchmark(query.get("benchmark_id"), key == "B" and not calls[key])
        else:
            try:
                data = response(name, key, query)
            except (KeyError, ValueError):
                errors.append("unexpected " + path)
                return route.fulfill(status=404, json={})
        calls[key] += 1
        if key == "C" or (name == "multi" and key == "review-price-batch"):
            pending[key] = (route, data)
            return
        route.fulfill(json=data)

    page.route("**/*", intercept)
    page.set_default_timeout(6000)
    section = "experiments" if name in ("multi", "single", "dense") else "deployments"
    page.goto(f"{ORIGIN}/{section}/{name}", wait_until="domcontentloaded")
    plots = page.locator(PLOTS)
    sides = page.locator(".review-side")
    matrix = page.get_by_test_id("cockpit-matrix")
    pin = page.locator("button[aria-keyshortcuts=Escape]")
    plot = plots.locator("tr:first-child td:nth-child(2)")

    def ready():
        """等待联动和图表重绘完成。"""
        page.wait_for_timeout(350)

    def bounds():
        """读取实际画布所在单元格，排除右轴。"""
        rects = [plot.nth(i).bounding_box() for i in range(plots.count())]
        assert len({(r["x"], r["width"]) for r in rects}) == 1, rects
        return rects

    def xy(i, x, y=0.4):
        """移动坐标用绘图比例，允许拖到右轴。"""
        r = bounds()[i]
        return r["x"] + r["width"] * x, r["y"] + r["height"] * y

    def dates():
        """无移动时也按三个实际表头取日期。"""
        labels = sides.locator(".cockpit-pane-header").all_inner_texts()
        values = [re.search(r"\d{4}-\d{2}-\d{2}", v)[0] for v in labels]
        assert len(set(values)) == 1 and len(values) == 3, values
        return values[0]

    def hit(i, x, click=False):
        """使用真实鼠标事件，不调用图表内部函数。"""
        pos = xy(i, x)
        page.mouse.move(*pos)
        if click:
            page.mouse.click(*pos)
        ready()
        return dates()

    def drag(i, x, y, dx, dy):
        """在同一实际画布上按比例拖动。"""
        page.mouse.move(*xy(i, x, y))
        page.mouse.down()
        page.mouse.move(*xy(i, x + dx, y + dy), steps=12)
        page.mouse.up()
        ready()
        expect(pin).to_have_count(0)

    def reset(i):
        """在任一图上使用上下文菜单复位。"""
        page.mouse.click(*xy(i, 0.4), button="right")
        page.get_by_text("重置视图", exact=True).last.click()
        ready()
        expect(pin).to_have_count(0)

    def fills():
        """成交方向和间距来自真实收益图上的标记，作为时间轴的独立标尺。"""
        paths = matrix.locator('svg path[stroke="currentColor"][stroke-width][d*="v8"]')
        return [
            [float(n) for n in re.findall(r"M([.\d]+)", v)]
            for v in paths.evaluate_all("ps=>ps.map(p=>p.getAttribute('d'))")
        ]

    def axes():
        """读右轴的底图，排除悬停十字线所在图层。"""
        return plots.evaluate_all(
            """els=>els.map(el=>
              el.querySelector('tr td:last-child canvas').toDataURL())"""
        )

    def release(key):
        """显式控制晚到顺序。"""
        route, data = pending.pop(key)
        route.fulfill(json=data)
        ready()

    expect(plots.first).to_be_visible()
    first = time.monotonic() - started
    expect(plots).to_have_count(3 if name == "statement" else 4)
    matrix.scroll_into_view_if_needed()
    ready()
    print(name, round(first, 3), calls, errors, flush=True)
    credit = plots.first.evaluate("el=>getComputedStyle(el,'::after').content")
    assert ("TradingView" in credit) == (name != "single")
    bounds()
    if name == "multi":
        assert (
            "189.00" in sides.first.inner_text()
            and "367.00" not in sides.first.inner_text()
        )
        start = hit(1, 0.32)
        assert hit(0, 0.32) == hit(3, 0.32) == start
        initial = fills()
        sell, buy = initial
        assert len(sell) == len(buy) == 2 and buy[0] < buy[1] == sell[0] < sell[1]
        assert "总仓位 70.00%\n持仓 3" in sides.last.inner_text()
        a = hit(1, 0.32, True)
        expect(pin).to_have_count(1)
        assert hit(0, 0.6) != a
        page.mouse.move(2, 2)
        ready()
        assert dates() == a
        hit(3, 0.32, True)
        expect(pin).to_have_count(0)
        hit(0, 0.45, True)
        page.keyboard.press("Escape")
        expect(pin).to_have_count(0)
        hit(1, 0.32)
        width = bounds()[1]["width"]
        page.mouse.wheel(width * 0.2, 0)
        ready()
        assert dates() == DAYS[DAYS.index(start) + 18], (start, dates())
        shifted = fills()
        assert shifted != initial
        release("review-price-batch")
        assert fills() == shifted
        assert "CCC" in sides.first.inner_text()
        assert "70.00%" in sides.last.inner_text()
        colors = sides.last.locator(
            'button[aria-pressed] span[style*="background-color"]'
        ).evaluate_all("els=>els.map(el=>el.style.backgroundColor)")
        assert len(set(colors)) == 3, colors
        page.get_by_text("买卖标记", exact=True).first.click()
        ready()
        assert fills() == shifted
        page.set_viewport_size(dict(width=1450, height=1150))
        ready()
        assert abs(fills()[0][0] / bounds()[1]["width"] - shifted[0][0] / width) < 0.003
        assert hit(1, 0.32) == DAYS[DAYS.index(start) + 18]
        page.set_viewport_size(dict(width=1500, height=1150))
        ready()
        hit(3, 0.44, True)
        reset(2)
        assert fills() == initial
        auto = axes()
        drag(1, 1.04, 0.26, 0, 0.4)
        scaled = axes()
        drag(1, 0.5, 0.25, 0, 0.4)
        moved = axes()
        assert auto[1] != scaled[1] != moved[1]
        assert all(auto[i] == scaled[i] == moved[i] for i in (0, 2, 3))
        reset(3)
        assert auto == axes()
        for i, dx in [(0, 0.4), (3, -0.4)]:
            drag(i, 0.5, 0.4, dx, 0)
            assert hit(1, 0.2 if dx > 0 else 0.8) == DAYS[-1]
            assert hit(2, 0.5) != DAYS[-1]
            reset(i)
            assert fills() == initial
        # 锁定时点移出视口后，离开画布仍保留该时点的读数，不能吸附到可见边缘。
        selected = hit(1, 0.15, True)
        page.mouse.wheel(bounds()[1]["width"] * 0.35, 0)
        ready()
        assert dates() != selected
        page.mouse.move(2, 2)
        ready()
        assert dates() == selected
        expect(pin).to_have_count(1)
        reset(1)
        assert calls["review-prices"] == calls["review-price-batch"] == 1
        assert not calls["catalog"]
        page.get_by_label("选择对照基准", exact=True).click()
        expect(page.get_by_text("Index A", exact=True)).to_be_visible()
        assert calls["catalog"] == 1 and not any(calls[k] for k in "ABC")
        for key in "AB":
            page.get_by_text("Index " + key, exact=True).click()
            ready()
            assert calls[key] == 1 and not calls["C"]
        page.get_by_text("重试", exact=True).last.click()
        ready()
        assert calls["B"] == 2 and calls["A"] == 1
        expect(page.get_by_text("重试", exact=True)).to_have_count(0)
        page.get_by_text("Index C", exact=True).click()
        ready()
        page.get_by_text("Index C", exact=True).click()
        release("C")
        page.keyboard.press("Escape")
        ready()
        expect(matrix.get_by_text("C", exact=True)).to_have_count(0)
        assert fills() == initial and hit(0, 0.32) == start
    elif name == "dense":
        side = sides.last
        full = matrix.get_by_role("button", name="完整", exact=True)
        summary = matrix.get_by_role("button", name="汇总", exact=True)
        for mode in (summary, full, summary):
            mode.click()
            expect(mode).to_have_attribute("aria-pressed", "true")
            expect(side).to_contain_text("总仓位 80.00%")
            expect(side).to_contain_text("持仓 100")
            expect(side).to_contain_text("S000")
            expect(side).to_contain_text("S099")
            expect(side).to_contain_text("0.80%")
        assert calls["review-positions"] == 3
    elif name == "single":
        assert "实际净数量\n50" in sides.last.inner_text()
        assert hit(0, 0.41) == hit(2, 0.41) == hit(3, 0.41)
    elif name == "statement":
        assert not calls["review-prices"] and not calls["candles"]
    else:
        canvas = plots.first.element_handle()
        page.wait_for_timeout(10500)
        assert calls["status"] >= 3 and calls[""] == calls["performance"] == 1
        assert canvas.evaluate("el=>el.isConnected")
    assert not errors and "请求失败" not in page.locator("body").inner_text(), errors
    matrix.screenshot(path=args.output / (name + ".png"))
    page.set_viewport_size(dict(width=390, height=844))
    ready()
    rects = bounds()
    for i in range(sides.count()):
        r = sides.nth(i).bounding_box()
        assert r["y"] > rects[0 if i == 0 else i + 1]["y"]
        if i < sides.count() - 1:
            assert r["y"] < rects[-1]["y"]
    matrix.screenshot(path=args.output / (name + "-narrow.png"))
    print("PASS", name, calls, flush=True)
    page.close()


def main():
    """可替换本地生产构建与浏览器。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist", type=Path, default=Path(__file__).resolve().parents[1] / "dist"
    )
    parser.add_argument("--chromium")
    parser.add_argument("--output", type=Path, default=Path("temp/review"))
    args = parser.parse_args()
    args.dist = args.dist.resolve(strict=True)
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chromium)
        for name in ("dense", "multi", "single", "statement", "strategy"):
            check(browser, args, name)
        browser.close()


if __name__ == "__main__":
    main()
