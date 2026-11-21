"""Browser check for the presence dots and the avatar fly-in (WorkSwarm patches a and b).

Needs the env from ../start.sh with the anchor-demo MCP server registered in
.local/workswarm-home/config/config.yaml (then restart with ../stop.sh && ../start.sh):

    mcp:
      servers:
        - name: anchor-demo
          enabled: true
          transport: stdio
          command: <SWARM_SRC>/.venv/bin/python
          args: ["<this dir>/anchor_card_mcp.py"]

Opens a team-mode chat, asks the leader to show the anchor card, opens the team
tab, then injects `team.member` and `team.member.presence` frames into the page's
own WebSocket. Remove the server again afterwards so demo leaders do not see it.

    /tmp/pwvenv/bin/python verify_presence_flyin.py [out_dir]
"""

import asyncio
import json
import re
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
URL = "http://127.0.0.1:27103/"
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/eb-verify")
MEMBERS = (("material", "资料专家"), ("finance-analyst", "财务分析专家"), ("chart", "图表专家"))


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    sockets = []

    def on_socket(ws):
        ws.connect_to_server()
        sockets.append(ws)

    def inject(event: str, payload: dict) -> None:
        frame = json.dumps({"type": "event", "event": event, "payload": payload}, ensure_ascii=False)
        for ws in sockets:
            ws.send(frame)

    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=CHROME, headless=True, args=["--no-proxy-server"])
        page = await browser.new_page(viewport={"width": 1600, "height": 960})
        await page.route_web_socket(re.compile(r"^wss?://(127\.0\.0\.1|localhost):\d+/.*"), on_socket)
        await page.goto(URL, wait_until="networkidle", timeout=60000)
        skip = page.get_by_text("跳过", exact=True)
        if await skip.count():
            await skip.first.click()
        await page.get_by_text("单Agent模式").first.click()
        await page.get_by_text("集群模式").first.click()
        await page.locator("[contenteditable=true]").first.click()
        await page.keyboard.type("先用 tool_search 搜索 show_team_card（anchor-demo MCP 服务器的工具），再调用它一次展示卡片，然后回复“好了”。不要创建成员、任务或团队。")
        await page.keyboard.press("Enter")

        frame = page.locator('[data-testid="chat-panel-mcp-app-view-frame"]')
        try:
            await frame.first.wait_for(state="visible", timeout=240000)
        except Exception:
            await page.screenshot(path=str(OUT / "no-card.png"))
            raise
        await page.wait_for_timeout(4000)  # card handshake + anchors
        session_id = page.url.rstrip("/").split("/")[-1]
        print("session", session_id, "sockets", len(sockets))

        # Open the expanded team tab so the member list is on screen.
        pane = page.locator('[data-testid="tool-panel-team-members-pane"]')
        await pane.first.wait_for(state="visible", timeout=60000)
        await pane.first.hover()
        buttons = pane.first.locator("button")
        await buttons.nth(await buttons.count() - 1).click()
        await page.wait_for_timeout(1500)
        await page.screenshot(path=str(OUT / "b0-before.png"))

        now = int(time.time() * 1000)
        for member_id, name in MEMBERS:
            inject(
                "team.member",
                {
                    "session_id": session_id,
                    "event": {
                        "type": "team.member.registered",
                        "member_id": member_id,
                        "status": "unstarted",
                        "name": name,
                        "display_name": name,
                        "role": "teammate",
                        "timestamp": now,
                    },
                },
            )
        shots = 0
        for _ in range(40):
            if await page.locator('[data-testid="team-member-fly-in"]').count():
                await page.screenshot(path=str(OUT / f"b1-flight-{shots}.png"))
                shots += 1
                if shots >= 3:
                    break
            await page.wait_for_timeout(60)
        await page.wait_for_timeout(1500)
        ghosts_left = await page.locator('[data-testid="team-member-fly-in"]').count()
        await page.screenshot(path=str(OUT / "b2-landed.png"))
        print("flight frames captured", shots, "ghosts left", ghosts_left)

        inject("team.member.presence", {"member_name": "material", "online": True, "instances": 2, "machine": "mac-a"})
        inject("team.member.presence", {"member_name": "finance-analyst", "online": True, "instances": 1, "machine": "mac-b"})
        inject("team.member.presence", {"member_name": "chart", "online": False, "instances": 0, "machine": ""})
        await page.wait_for_timeout(800)
        dots = page.locator('[data-testid="team-area-member-item-presence"]')
        print("presence dots", await dots.count(), [await dots.nth(i).get_attribute("aria-label") for i in range(await dots.count())])
        panel = page.locator('[data-testid="tool-panel-expanded-team"]')
        await (panel.first if await panel.count() else page).screenshot(path=str(OUT / "a-presence.png"))
        await page.screenshot(path=str(OUT / "a-presence-full.png"))
        await browser.close()


asyncio.run(main())
