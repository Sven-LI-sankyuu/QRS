"""用真实浏览器检查本机生产构建的首屏。只读访问有代表数据的工作区，不输出业务原文。"""

import argparse
import time
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from playwright.sync_api import Error, sync_playwright

BUDGET_MS = 1500
# 目录同时作为详情样本入口。有明确的回归对象时，可追加本机的详情路径。
LISTS = {
    "/strategies": "strategies",
    "/experiments?mode=backtest": "experiments",
    "/factors": "factors",
    "/experiments?mode=research": "experiments",
    "/deployments?env=paper": "deployments",
    "/deployments?env=live": "deployments",
}
PAGES = {
    "/": 'main [data-testid="overview-assets"] a[href*="experiments"]',
    **{route: f'main tbody a[href^="/{kind}/"]' for route, kind in LISTS.items()},
    "/data": "main tbody td:not([colspan])",
    "/market-watch": "main [data-layout] .watch-row",
    "/docs": "main article p",
    "/settings": "main tbody td:not([colspan])",
    "/about": "h1 + p",
}
DETAILS = {
    "deployments": 'main [data-testid="deployment-identity-strip"]',
    "experiments": 'main [data-testid="experiment-identity-strip"]',
    "strategies": "main code",
    "factors": "main code",
}
# 两次绘制之间确认业务内容可见。页面内导航排除旧节点，直接访问从 navigationStart 计时。
MEASURE = """async ([selector, href]) => {
  const old = new Set(href ? document.querySelectorAll(selector) : [])
  const link = href && Array.from(document.links)
    .find(a => a.getAttribute('href') === href)
  if (href && !link) return null
  const start = href ? performance.now() : 0
  if (link) link.click()
  const visible = el => {
    const r = el.getBoundingClientRect()
    return el.isConnected && r.width && r.height && r.top < innerHeight &&
      r.bottom > 0 &&
      r.left < innerWidth && r.right > 0 &&
      el.checkVisibility({opacityProperty:true,visibilityProperty:true}) &&
      el.innerText.trim() &&
      (!selector.includes('overview-assets') || /[0-9]/.test(el.innerText))
  }
  const paint = () => new Promise(resolve => requestAnimationFrame(resolve))
  while (performance.now() - start < 10000) {
    await paint()
    const node = Array.from(document.querySelectorAll(selector))
      .find(e => !old.has(e) && visible(e))
    if (!node) continue
    await paint()
    if (visible(node)) return Math.ceil(performance.now() - start)
  }
  return null
}"""


def wait_ready(port):
    """只探测本地前端转发的 API 健康状态，不提前打开业务页面。"""
    started = time.monotonic()
    while time.monotonic() - started < 60:
        connection = HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", "/health")
            response = connection.getresponse()
            if response.status == 200 and response.getheader("X-QRS-Health") == "api":
                print(f"等待服务就绪 {time.monotonic() - started:.2f} 秒", flush=True)
                return
        except (HTTPException, OSError):
            pass
        finally:
            connection.close()
        time.sleep(0.1)
    raise RuntimeError("未通过本地网页服务的 API 健康检查")


def check(browser, port, samples, cold_entry=None):
    """每次直达都新建浏览器上下文，另测目录内进入详情和连续侧栏切换。"""
    failures = []
    base = f"http://127.0.0.1:{port}"

    def measure(page, name, selector, href=None):
        """缺样本、缺实质内容和超过预算都不能通过。"""
        try:
            elapsed = page.evaluate(MEASURE, [selector, href])
        except Error as exc:
            raise RuntimeError(f"{name} 浏览器测量失败，{type(exc).__name__}") from exc
        passed = elapsed is not None and elapsed <= BUDGET_MS
        print(
            "PASS" if passed else "FAIL",
            name,
            f"{elapsed} ms" if elapsed else "未测得内容",
            flush=True,
        )
        if not passed:
            failures.append(name)
        return elapsed is not None

    first = True

    def fresh(route):
        """独立缓存和站点存储，避免前一个页面为直达预热浏览器。"""
        nonlocal first
        page = browser.new_page(viewport={"width": 1470, "height": 900})
        if first:
            # 和首屏判定共用可见文本口径，避免缺字形时逐页等待超时。
            page.set_content("<span>123</span>")
            if page.locator("span").inner_text() != "123":
                raise RuntimeError("浏览器无法渲染数字，请检查测试环境的字体配置")
            wait_ready(port)
            time.sleep(3)
            first = False
        page.goto(base + route, wait_until="domcontentloaded", timeout=15000)
        return page

    if cold_entry:
        page = fresh(cold_entry)
        selector = PAGES.get(cold_entry) or DETAILS[cold_entry.split("/")[1]]
        measure(page, "首次直达", selector)
        page.close()
        return int(bool(failures))

    details = {}
    for route, selector in PAGES.items():
        page = fresh(route)
        if measure(page, route, selector) and route in LISTS:
            kind = LISTS[route]
            target = page.locator(selector).first.get_attribute("href")
            if target:
                details[target] = route
                measure(page, route + " → 详情", DETAILS[kind], target)
        page.close()
    for idx, route in enumerate(samples):
        details.setdefault(route, f"附加样本 {idx + 1}")
    for route, label in details.items():
        page = fresh(route)
        measure(page, label + " 详情直达", DETAILS[route.split("/")[1]])
        page.close()

    page = fresh("/strategies")
    if measure(page, "连续导航起点", PAGES["/strategies"]):
        for route, selector in PAGES.items():
            if not measure(page, "侧栏 " + route, selector, route):
                break
    page.close()
    return int(bool(failures))


def main():
    """只允许本机服务和站内详情路径，不读取认证文件。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium")
    parser.add_argument("--port", type=int, default=16888)
    parser.add_argument("--cold-entry", help="单测指定入口，配合新起的隔离服务使用")
    parser.add_argument("samples", nargs="*")
    args = parser.parse_args()
    if args.cold_entry is not None and args.samples:
        parser.error("单入口测试与全量回归分开运行")
    routes = args.samples if args.cold_entry is None else [args.cold_entry]
    for route in routes:
        if args.cold_entry is not None and route in PAGES:
            continue
        parsed = urlsplit(route)
        parts = parsed.path.split("/")
        if (
            parsed.netloc
            or parsed.scheme
            or len(parts) != 3
            or parts[0]
            or parts[1] not in DETAILS
            or not parts[2]
        ):
            parser.error("请使用站内详情路径")
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=args.chromium)
        try:
            return check(browser, args.port, args.samples, args.cold_entry)
        finally:
            browser.close()


if __name__ == "__main__":
    raise SystemExit(main())
