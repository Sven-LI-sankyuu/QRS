"""用本机 Chromium 核对官网或 About 的四语提示词、剪贴板和切换状态。"""

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

MESSAGES = Path(__file__).resolve().parents[1] / "src/lib/i18n/messages"


def check(browser, args, locale):
    """在独立窄屏页面核对当前语言、实际复制文本与过期请求。"""
    messages = json.loads((MESSAGES / locale[:2] / "brand.json").read_text())
    page = browser.new_page(
        permissions=["clipboard-read", "clipboard-write"],
        viewport={"width": 360, "height": 820},
    )
    page.add_init_script(f"localStorage.setItem('qrs.locale','{locale}')")
    calls = []
    page.on("request", lambda r: calls.append(r.url) if "/api/" in r.url else None)
    page.set_default_timeout(6000)
    page.goto(args.url, wait_until="domcontentloaded")
    plugin = page.get_by_role("button", name=messages["brand.dshPlugin"], exact=True)
    for selected in [False, True] if args.plugin else [False]:
        if selected:
            plugin.focus()
            page.keyboard.press("Space")
        prompt = messages[
            "brand.dshPrompt"
            if selected
            else "brand.installHttpsGithubComSvenLiSankyuu"
        ]
        preview = page.get_by_text(prompt, exact=True)
        preview.wait_for()
        if args.plugin:
            assert plugin.get_attribute("aria-pressed") == str(selected).lower()
        else:
            assert plugin.count() == 0
        label = messages["brand.copyDshPrompt" if selected else "brand.copySetupPrompt"]
        page.get_by_role("button", name=label, exact=True).click()
        page.wait_for_function(
            "(text)=>navigator.clipboard.readText().then(s=>s===text)", arg=prompt
        )
        assert (
            preview.evaluate("""e => {
          const selection = window.getSelection()
          selection.selectAllChildren(e)
          return String(selection)
        }""")
            == prompt
        )
    if args.plugin and locale == "zh-CN":
        page.get_by_test_id("language-select").first.click()
        page.get_by_role("option", name="English").first.click()
        copy = page.get_by_text("Copy plugin installation prompt", exact=True)
        copy.wait_for()
        page.evaluate(
            "()=>{navigator.clipboard.writeText=()=>new Promise(r=>window.done=r)}"
        )
        copy.click()
        page.get_by_text("Direct install", exact=True).click()
        page.evaluate("()=>window.done()")
        direct = page.get_by_text("Copy installation prompt", exact=True)
        direct.wait_for()
        page.evaluate(
            "()=>{navigator.clipboard.writeText=()=>Promise.reject('denied')}"
        )
        direct.click()
        page.get_by_text("denied", exact=False).first.wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if not urlsplit(args.url).path.endswith("/about"):
        assert not calls, calls
    print(locale, "PASS", flush=True)
    page.close()


def main():
    """仅在指定的本机预览地址测试，公开入口默认只显示通用指令。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--chromium")
    parser.add_argument("--plugin", action="store_true")
    args = parser.parse_args()
    if urlsplit(args.url).hostname not in {"localhost", "127.0.0.1"}:
        parser.error("请使用本机预览地址")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chromium)
        for locale in ("zh-CN", "zh-Hans", "en-US", "ja-JP", "ko-KR"):
            check(browser, args, locale)
        browser.close()


if __name__ == "__main__":
    main()
