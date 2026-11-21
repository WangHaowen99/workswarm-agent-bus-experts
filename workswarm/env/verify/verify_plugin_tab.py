"""Browser check for application-plugin tabs in 专家管理 (WorkSwarm patch c).

Serves a fake /api/application-plugins manifest with one `agent-management:` tab and
one ordinary `app:` page, then checks that the tab hosts the plugin iframe and the
nav rail lists only the ordinary page.

    /tmp/pwvenv/bin/python verify_plugin_tab.py [out_dir]
"""

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
URL = "http://127.0.0.1:27103/"
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/eb-verify")

MANIFEST = {
    "api_version": 1,
    "plugins": [
        {
            "plugin_id": "expert-bus",
            "plugin_version": "0.1.0",
            "id": "expert-bus-online",
            "nav_key": "agent-management:online-experts",
            "title": "在线专家",
            "render_mode": "iframe",
            "entry_url": "/api/application-plugins/expert-bus/assets/online.html",
            "position": 10,
        },
        {
            "plugin_id": "expert-bus",
            "plugin_version": "0.1.0",
            "id": "expert-bus-page",
            "nav_key": "app:expert-bus",
            "title": "专家总线",
            "render_mode": "iframe",
            "entry_url": "/api/application-plugins/expert-bus/assets/index.html",
            "position": 20,
        },
    ],
}

CARDS = [("资料专家", "material", "1/1"), ("财务分析专家", "finance-analyst", "2/2"), ("资本分析专家", "capital-analyst", "1/2")]
PAGE = "<!doctype html><meta charset=utf-8><body style='margin:0;font:14px -apple-system,sans-serif'>" + "".join(
    f"<div style='display:inline-block;width:260px;margin:0 16px 16px 0;padding:16px;border:1px solid #e4e4e7;"
    f"border-radius:12px'><b>{name}</b> <span style='float:right;color:#16a34a'>{online} 在线</span>"
    f"<div style='color:#888'>@{agent}</div></div>"
    for name, agent, online in CARDS
) + "</body>"


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=CHROME, headless=True, args=["--no-proxy-server"])
        page = await browser.new_page(viewport={"width": 1440, "height": 900})

        async def manifest(route):
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(MANIFEST))

        async def asset(route):
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=PAGE)

        await page.route("**/application-plugins", manifest)
        await page.route("**/application-plugins/expert-bus/assets/**", asset)
        await page.goto(URL, wait_until="networkidle", timeout=60000)
        skip = page.get_by_text("跳过", exact=True)
        if await skip.count():
            await skip.first.click()

        rail = page.locator('[data-testid="session-sidebar-rail"]')
        rail_text = await rail.inner_text()
        print("rail shows app page:", "专家总线" in rail_text, "| rail shows tab:", "在线专家" in rail_text)

        await rail.get_by_text("专家", exact=True).first.click()
        tabs = page.locator('[data-testid="agent-management-primary-tabs"]')
        await tabs.wait_for(state="visible", timeout=30000)
        print("tabs:", (await tabs.inner_text()).split())
        await tabs.get_by_text("在线专家").click()
        frame = page.locator('[data-testid="agent-management-extra-tab"] iframe')
        await frame.wait_for(state="visible", timeout=30000)
        box = await frame.bounding_box()
        print("plugin iframe", await frame.get_attribute("src"), "size", round(box["width"]), "x", round(box["height"]))
        print("toolbar search hidden:", await page.locator('[data-testid="agent-management-search"]').count() == 0)
        await page.screenshot(path=str(OUT / "c-plugin-tab.png"))

        await tabs.get_by_text("专家广场").click()
        await page.wait_for_timeout(800)
        print("back to catalog, iframe gone:", await page.locator('[data-testid="agent-management-extra-tab"]').count() == 0)
        await page.screenshot(path=str(OUT / "c-catalog.png"))
        await browser.close()


asyncio.run(main())
