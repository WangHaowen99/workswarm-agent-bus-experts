"""End-to-end run of the two expert-bus stories in the source-run WorkSwarm (Playwright, 1440x900).

    /tmp/pwvenv/bin/python e2e_stories.py online            # 在线专家 tab (experts.png / launch.gif)
    /tmp/pwvenv/bin/python e2e_stories.py story1 [--record] [--pause] [--offline chart]
                                                  # first run: explore → graph → 确认开工 → stations → 批准并交付
    /tmp/pwvenv/bin/python e2e_stories.py story2 [--record]  # saved team, chart stopped → readiness → visualizer → graph
    /tmp/pwvenv/bin/python e2e_stories.py teams              # the saved team: plugin drawer + native 专家团
    /tmp/pwvenv/bin/python e2e_stories.py steps --goal "给 A 公司写一份授信调查报告" --name credit
                                                  # step mode (contracts §9): the leader splits the task into steps,
                                                  # explore card (gates, evidence, ranking) → graph with versions →
                                                  # 选人记录 → 确认开工 → members run the steps → 批准并交付

Screenshots (and the screen recording with --record) go to .local/e2e/<story>/;
timeline.json there lists each key moment with its time since the message was sent.
Both stories stop at the graph until the card's 确认开工 is clicked (checked: no member joins, the plan stays
proposed), and end with 批准并交付. --pause clicks 暂停 once 查数 is done and 继续 20 s later (held nodes are
noted); --offline <agent> stops that expert after 确认开工 and clicks the card's 换成… once its node is offline.
story1 ends by saving the explored team as 年报经营分析团 (the card's 保存为专家团); story2 stops the
chart expert first (POST /api/stop) and starts from the native 专家团 (专家管理 → 我的专家 → 专家团 → 使用).
Needs: expert-bus service :18300, node agent, experts launched through it, WorkSwarm :27103.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from playwright.async_api import Page, async_playwright

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
UI = "http://127.0.0.1:27103"
API = "http://127.0.0.1:18300/api"
OUT = Path(__file__).resolve().parents[3] / ".local" / "e2e"
GOAL = "编制工行 2025 年报的「经营分析」章节，交付前要过数值和引用核验。"
GOAL2 = "编制工行 2025 年报的「经营分析」章节。"  # run.gif uses 建行; only ICBC 2025 data is indexed
TEAM = "年报经营分析团"
DONE = "待你在卡片上批准"  # the leader's last line (service/expertbus_service/plan.py NEXT)


def api(method: str, path: str, body: dict | None = None) -> Any:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # local: no proxy
    with opener.open(req, timeout=10) as r:
        return json.loads(r.read() or b"null")


class Run:
    def __init__(self, page: Page, out: Path) -> None:
        self.page, self.out, self.t0 = page, out, time.monotonic()
        self.moments: list[dict[str, Any]] = []
        out.mkdir(parents=True, exist_ok=True)

    def since(self) -> float:
        return round(time.monotonic() - self.t0, 1)

    async def shot(self, name: str, note: str = "") -> None:
        path = self.out / f"{len(self.moments) + 1:02d}-{name}.png"
        await self.page.screenshot(path=str(path))
        self.moments.append({"name": name, "t": self.since(), "file": path.name, "note": note})
        print(f"[{self.since():7.1f}s] {name} {note}", flush=True)
        (self.out / "timeline.json").write_text(json.dumps(self.moments, ensure_ascii=False, indent=1), encoding="utf-8")

    async def shot_card(self, name: str, note: str = "") -> None:
        """The whole card frame that shows the graph (the chat column cuts it), scrolled into view first."""
        for el in reversed(await self.page.query_selector_all("iframe")):  # the newest card
            try:
                frame = await el.content_frame()
                if frame is None or not await frame.evaluate("!!(window.EBGraph && window.EBGraph.planId)"):
                    continue
                await el.scroll_into_view_if_needed()
                path = self.out / f"{len(self.moments) + 1:02d}-{name}.png"
                await el.screenshot(path=str(path))
            except Exception:  # noqa: BLE001 - detached frame
                continue
            self.moments.append({"name": name, "t": self.since(), "file": path.name, "note": note})
            print(f"[{self.since():7.1f}s] {name} {note}", flush=True)
            return

    async def wait(self, js: str, timeout: float, every: float = 0.5) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if await self.page.evaluate(js):
                    return True
            except Exception:  # noqa: BLE001 - page navigating
                pass
            await asyncio.sleep(every)
        return False

    async def text(self) -> str:
        # a renderer busy with the cards can stall evaluate; give up on this poll instead of hanging
        try:
            return await asyncio.wait_for(self.page.evaluate("document.body.innerText"), 15)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            return ""


TEAMS = Path(__file__).resolve().parents[3] / ".local" / "workswarm-home" / ".agent_teams"


async def leader_done(run: Run) -> bool:
    """Whether the editor's delivery is in the session's outputs (the leader's last line follows it)."""
    sid = run.page.url.rsplit("/", 1)[-1]
    found = list(TEAMS.glob(f"jiuwen_team_{sid}/team-workspace/artifacts/*/*/outputs/final-*.md"))
    if found:
        await asyncio.sleep(20)
    return bool(found)


# ---- page helpers --------------------------------------------------------------------------------
HAS_CARD = "[...document.querySelectorAll('iframe')].some(f => f.getBoundingClientRect().height > 120)"


async def card_text(page: Page) -> str:
    """Text of the MCP App card frames that the page can read (best effort)."""
    out = []
    for frame in page.frames[1:]:
        try:
            out.append(await asyncio.wait_for(frame.evaluate("document.body ? document.body.innerText : ''"), 5))
        except Exception:  # noqa: BLE001 - cross-origin, detached or busy
            pass
    return "\n".join(out)


async def wait_card(run: Run, needle: str, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if needle in await card_text(run.page):
            return True
        await asyncio.sleep(0.4)
    return False
MEMBERS = "document.querySelectorAll('[data-testid=team-area-member-item]').length"


async def press_in_card(run: Run, selector: str, timeout: float) -> bool:
    """Click the first element matching ``selector`` in any card frame (the graph's buttons carry data-act)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for frame in reversed(run.page.frames[1:]):  # the newest card first (a leader may explore twice)
            try:
                btn = frame.locator(selector)
                if await btn.count():
                    await btn.first.scroll_into_view_if_needed()
                    await btn.first.click()
                    return True
            except Exception:  # noqa: BLE001 - detached or cross-origin frame
                continue
        await asyncio.sleep(0.5)
    return False


async def plan_of_card(page: Page) -> dict[str, Any] | None:
    """The plan the newest card's graph shows, read from the service (window.EBGraph.planId)."""
    for frame in reversed(page.frames[1:]):
        try:  # a frame busy animating can stall evaluate: skip it this round
            pid = await asyncio.wait_for(frame.evaluate("window.EBGraph ? window.EBGraph.planId : ''"), 5)
        except Exception:  # noqa: BLE001 - detached, cross-origin or slow
            continue
        if pid:
            return api("GET", f"/plans/{pid}")
    return None


def node_states(plan: dict[str, Any] | None, state: str) -> list[str]:
    return [n["id"] for r in (plan or {}).get("rows", []) for n in r["nodes"] if n["state"] == state]


async def allow_if_asked(run: Run, shot: str) -> None:
    """The host may ask before a card acts: a tool call (拒绝 / 在此应用中始终允许 / 允许) or a message
    to the agent (「… 请求向 Agent 发送以下消息」 取消 / 发送)."""
    allow = run.page.get_by_role("button", name="允许", exact=True).or_(
        run.page.get_by_role("button", name="发送", exact=True))
    try:
        await allow.first.wait_for(timeout=8000)
        await run.shot(shot)
        await allow.first.click()
    except Exception:  # noqa: BLE001 - nothing asked
        pass


async def confirm(run: Run, offline: str = "") -> None:
    """The graph shows with 确认开工 and nothing starts before the click; then the click starts the run."""
    page = run.page
    if not await wait_card(run, "确认开工", 240):
        await run.shot("no-graph")
        return
    await page.wait_for_timeout(1500)
    await run.shot("graph-proposed")
    await page.wait_for_timeout(20000)  # the leader's turn ends on one line; nobody may join meanwhile
    plan = await plan_of_card(page)
    await run.shot("before-confirm", f"plan={plan and plan['state']} members={await page.evaluate(MEMBERS)}")
    if not await press_in_card(run, "[data-act=confirm]", 10):
        print("no 确认开工 button found", flush=True)
        return
    await allow_if_asked(run, "confirm-approval")
    await page.wait_for_timeout(1500)
    await run.shot("graph-confirmed", f"plan={(await plan_of_card(page) or {}).get('state')}")
    if offline:
        print("stopped", offline, api("POST", "/stop", {"agent_id": offline, "machine_id": "mac-local"}), flush=True)


async def approve(run: Run) -> None:
    if await press_in_card(run, "[data-act=approve]", 120):
        await run.page.wait_for_timeout(1500)
        await run.shot("delivered", f"plan={(await plan_of_card(run.page) or {}).get('state')}")
    else:
        await run.shot("no-approve")


async def collapse_sidebar(page: Page) -> None:
    btn = page.locator('[data-testid=multi-session-sidebar-collapse]')
    if await btn.count():
        await btn.first.click()


async def team_mode(page: Page) -> None:
    await page.get_by_test_id("chat-panel-mode-select-trigger").click()
    await page.locator('[data-testid=chat-panel-mode-select-option][data-variant=team]').click()


async def send(page: Page, text: str) -> None:
    await page.get_by_test_id("chat-panel-input").click()
    await page.keyboard.insert_text(text)
    await page.wait_for_timeout(300)
    await page.keyboard.press("Enter")


async def open_team_area(run: Run) -> None:
    """Open the detail panel as a column (任务 / 团队, member list = fly-in target with presence dots),
    as the mockups lay it out, and widen the chat column; the floating panel would cover the cards."""
    page = run.page
    if await run.wait("location.pathname.startsWith('/chat/web_') && "
                      "!!document.querySelector('[data-testid=chat-panel-header-expand-toggle]')", 60):
        await page.wait_for_timeout(600)
        await page.get_by_test_id("chat-panel-header-expand-toggle").click()
        await page.wait_for_timeout(800)
        await widen_chat(page)


async def widen_chat(page: Page, to_x: int = 640) -> None:
    """Drag the chat | team-area divider so the chat column is about as wide as in the mockups."""
    x = await page.evaluate("""() => { for (let x = 360; x < 900; x += 2) {
        const e = document.elementFromPoint(x, 450); if (e && getComputedStyle(e).cursor.includes('resize')) return x; }
        return null }""")
    if x:
        await page.mouse.move(x, 450)
        await page.mouse.down()
        await page.mouse.move(to_x, 450, steps=8)
        await page.mouse.up()
        await page.wait_for_timeout(500)


async def click_text_in(page: Page, text: str, min_x: int = 0, max_y: int = 10_000) -> bool:
    """Click the first visible element whose own text is ``text`` inside a screen region."""
    box = await page.evaluate("""([text, minX, maxY]) => {
        for (const e of document.querySelectorAll('button, [role=tab], div, span')) {
          if (e.childElementCount > 2 || (e.innerText || '').trim() !== text) continue;
          const r = e.getBoundingClientRect();
          if (r.width && r.height && r.x >= minX && r.y <= maxY) return [r.x + r.width / 2, r.y + r.height / 2];
        }
        return null }""", [text, min_x, max_y])
    if box:
        await page.mouse.click(*box)
        return True
    return False


async def follow(run: Run, timeout: float, pause: bool = False, swap: bool = False) -> None:
    """Key moments while the stations run: analysts working (one member's stream), task list, done;
    with ``pause`` 暂停 / 继续 once, with ``swap`` the card's 换成… for an expert that went offline."""
    page = run.page
    streamed = tasks = paused = swapped = False
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        body = await run.text()
        if not streamed and "「查数」" in body:  # the leader's progress line: analysts are on now
            await page.wait_for_timeout(9000)
            rows = page.locator('[data-testid=team-area-member-item]')
            for i in range(await rows.count()):
                label = await rows.nth(i).inner_text()
                if label.startswith("财务分析") or label.startswith("风险分析"):
                    await rows.nth(i).click()
                    await page.wait_for_timeout(1500)
                    break
            await run.shot("member-stream")
            streamed = True
            continue
        if streamed and pause and not paused and await press_in_card(run, "[data-act=pause]", 5):
            paused = True
            await page.wait_for_timeout(20000)
            await run.shot("paused", f"held={node_states(await plan_of_card(page), 'held')}")
            await press_in_card(run, "[data-act=resume]", 10)
            await page.wait_for_timeout(1500)
            await run.shot("resumed")
            continue
        if swap and not swapped and await wait_card(run, "已下线", 1):
            await page.wait_for_timeout(1500)
            await run.shot("expert-offline", f"offline={node_states(await plan_of_card(page), 'offline')}")
            if await press_in_card(run, "[data-act=swap]", 30):
                swapped = True
                await page.wait_for_timeout(2000)
                await run.shot("swapped")
            continue
        if streamed and not tasks and "「分析」" in body:
            if await click_text_in(page, "任务", min_x=500, max_y=70):
                await page.wait_for_timeout(1500)
                await run.shot("tasks")
                await click_text_in(page, "团队", min_x=500, max_y=70)
            tasks = True
        if DONE in body:
            await page.wait_for_timeout(1500)
            await run.shot("done")
            return
        if not body and await leader_done(run):  # page stalled: fall back to the leader's log line
            await run.shot("done")
            return
        await asyncio.sleep(2)
    await run.shot("timeout")


# ---- stories -----------------------------------------------------------------------------------
async def story1(run: Run, pause: bool = False, offline: str = "") -> None:
    page = run.page
    await page.goto(UI + "/chat/new", wait_until="networkidle")
    await collapse_sidebar(page)
    await team_mode(page)
    await send(page, GOAL)
    run.t0 = time.monotonic()
    await run.shot("sent")
    await open_team_area(run)
    if await run.wait(HAS_CARD, 120):
        await page.wait_for_timeout(2500)
        await run.shot("explore-card")
        if await wait_card(run, "试答中", 60):
            await run.shot("explore-trial")
    await confirm(run, offline)
    if await run.wait(f"{MEMBERS} > 1", 240, 0.2):
        await page.wait_for_timeout(400)
        await run.shot("members-fly-in")
    if await run.wait(f"{MEMBERS} >= 9", 60):
        await run.shot("members-joined")
    await follow(run, 1500, pause=pause, swap=bool(offline))
    await approve(run)
    await save_team(run)


async def save_team(run: Run) -> None:
    """Click 保存为专家团 in the explore card, name the team and allow the card's tool call."""
    page = run.page
    for frame in page.frames:
        btn = frame.locator(".savectl button")  # in the graph footer while the graph is proposed or delivered
        try:
            if not await btn.count():
                continue
        except Exception:  # noqa: BLE001 - detached frame
            continue
        await btn.first.scroll_into_view_if_needed()
        await btn.first.click()
        await frame.locator(".savectl input").fill(TEAM)
        await frame.locator(".savectl [data-ok]").click()
        break
    else:
        print("no 保存为专家团 button found", flush=True)
        return
    # the host asks before an app calls a tool
    await allow_if_asked(run, "save-approval")
    for _ in range(30):
        if any(t["name"] == TEAM for t in api("GET", "/teams")):
            break
        await asyncio.sleep(1)
    await page.wait_for_timeout(1500)
    await run.shot("team-saved-card")


async def save_only(run: Run, session: str) -> None:
    page = run.page
    await page.goto(f"{UI}/chat/{session}", wait_until="networkidle")
    await collapse_sidebar(page)
    await page.wait_for_timeout(2000)
    # cards mount when scrolled into view; the explore card sits near the top of the session
    for _ in range(20):
        await page.evaluate("document.querySelector('[data-testid=chat-panel-scroll]')?.scrollBy(0, -1500)")
        await page.wait_for_timeout(500)
        if await page.evaluate(HAS_CARD):
            break
    await run.wait(HAS_CARD, 30)
    for _ in range(60):  # the card replays its exploration before 保存为专家团 shows
        if "保存为专家团" in await card_text(page):
            break
        await page.wait_for_timeout(1000)
    await save_team(run)


async def story2(run: Run) -> None:
    page = run.page
    teams = [t for t in api("GET", "/teams") if t["name"] == TEAM]
    if not teams:
        raise SystemExit(f"no saved team {TEAM}; run story1 first")
    pid = "eb-" + teams[0]["id"].lower()
    stop = api("POST", "/stop", {"agent_id": "chart", "machine_id": "mac-local"})
    print("stopped chart:", stop, flush=True)
    for _ in range(40):  # RDC drops it within ~15 s
        if api("GET", "/experts/chart")["online"] == 0:
            break
        await asyncio.sleep(1)
    await page.goto(UI + "/", wait_until="networkidle")
    await collapse_sidebar(page)
    await page.get_by_text("专家", exact=True).first.click()
    await page.wait_for_timeout(800)
    await click_text_in(page, "我的专家", min_x=100, max_y=200)
    await page.wait_for_timeout(800)
    await click_text_in(page, "专家团", min_x=100, max_y=260)
    card = page.get_by_test_id(f"agent-group-card-{pid}")
    await card.wait_for(timeout=15000)
    await page.wait_for_timeout(800)
    await run.shot("my-groups")
    await card.hover()  # the action button shows on hover, under the header
    await card.get_by_test_id("agent-group-card-action").click(force=True)
    await page.wait_for_timeout(1500)
    await page.get_by_test_id("chat-panel-input").click()
    await page.keyboard.insert_text(GOAL2)
    await run.shot("input-chips")
    await page.keyboard.press("Enter")
    run.t0 = time.monotonic()
    await open_team_area(run)
    if await run.wait(HAS_CARD, 120):
        await page.wait_for_timeout(2500)
        await run.shot("readiness-card")
    if await wait_card(run, "离线", 60):
        await page.wait_for_timeout(1500)
        await run.shot("readiness-offline")
    if await run.wait("document.body.innerText.includes('全员就绪')", 180):
        await run.shot("readiness-replaced")
    await confirm(run)
    if await run.wait(f"{MEMBERS} > 1", 300, 0.2):
        await page.wait_for_timeout(400)
        await run.shot("members-fly-in")
    if await run.wait(f"{MEMBERS} >= 9", 60):
        await run.shot("members-joined")
    await follow(run, 1500)
    await approve(run)


async def steps_story(run: Run, goal: str) -> None:
    """Step mode: whatever steps the leader makes of ``goal``, the card and the graph that follow them."""
    page = run.page
    await page.goto(UI + "/chat/new", wait_until="networkidle")
    await collapse_sidebar(page)
    await team_mode(page)
    await send(page, goal)
    run.t0 = time.monotonic()
    await run.shot("sent")
    await open_team_area(run)
    if await run.wait(HAS_CARD, 180):
        await page.wait_for_timeout(2500)
        await run.shot("explore-card")
        if await wait_card(run, "验收", 90):  # evidence tags: the gates have been walked
            await page.wait_for_timeout(1500)
            await run.shot("explore-evidence")
    if not await wait_card(run, "确认开工", 300):
        await run.shot("no-graph")
        return
    await page.wait_for_timeout(2500)
    await run.shot("graph-proposed")
    plan = None
    for _ in range(20):  # the graph's plan id is set once its first view has loaded
        plan = await plan_of_card(page)
        if plan:
            break
        await page.wait_for_timeout(500)
    await run.shot_card("graph-card")
    if plan and plan.get("selection_id"):
        rec = api("GET", f"/selections/{plan['selection_id']}")
        steps = [{k: st.get(k) for k in ("key", "title", "capability", "depends_on", "duty")} for st in rec["steps"]]
        print("LEADER STEPS " + json.dumps(steps, ensure_ascii=False), flush=True)
        (run.out / "steps.json").write_text(json.dumps({"plan_id": plan["plan_id"], "selection_id": rec["selection_id"],
                                                        "steps": steps}, ensure_ascii=False, indent=1), encoding="utf-8")
    if await press_in_card(run, "[data-act=record]", 10):
        await page.wait_for_timeout(2000)
        await run.shot_card("selection-record")
        await press_in_card(run, "[data-act=record]", 5)
        await page.wait_for_timeout(800)
    await page.wait_for_timeout(15000)  # nobody joins before the user confirms
    await run.shot("before-confirm", f"plan={(await plan_of_card(page) or {}).get('state')} "
                                     f"members={await page.evaluate(MEMBERS)}")
    if not await press_in_card(run, "[data-act=confirm]", 10):
        print("no 确认开工 button found", flush=True)
        return
    await allow_if_asked(run, "confirm-approval")
    await page.wait_for_timeout(1500)
    await run.shot("graph-confirmed", f"plan={(await plan_of_card(page) or {}).get('state')}")
    if await run.wait(f"{MEMBERS} >= 1", 240, 0.2):  # a one-step graph has one member
        await page.wait_for_timeout(600)
        await run.shot("members-fly-in")
    await follow_steps(run, 1800)
    await approve(run)


async def follow_steps(run: Run, timeout: float) -> None:
    """One shot whenever another node of the graph is done, one of a member's stream, then the leader's last line."""
    page = run.page
    done: set[str] = set()
    streamed = False
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        plan = await plan_of_card(page)
        now_done = set(node_states(plan, "done")) | set(node_states(plan, "skipped"))
        running = node_states(plan, "running")
        if not streamed and running and done:  # a later step is on: show its member's stream
            name = next((n["display_name"] for r in plan["rows"] for n in r["nodes"] if n["id"] == running[0]), "")
            rows = page.locator("[data-testid=team-area-member-item]")
            for i in range(await rows.count()):
                if name and (await rows.nth(i).inner_text()).startswith(name):
                    await rows.nth(i).click()
                    break
            await page.wait_for_timeout(6000)
            await run.shot("member-stream", f"running={running}")
            streamed = True
        new = sorted(now_done - done)
        if new and plan and plan.get("state") not in ("ready", "delivered"):
            await page.wait_for_timeout(1200)
            await run.shot(f"done-{len(now_done)}", f"done={new} state={plan.get('state')}")
        done |= now_done
        body = await run.text()
        if DONE in body or "待你在卡片上批准" in body or (plan and plan.get("state") == "ready" and "全部完成" in body):
            await page.wait_for_timeout(2000)
            await run.shot("done", f"plan={plan and plan.get('state')}")
            await run.shot_card("graph-done")
            return
        await asyncio.sleep(2)
    await run.shot("timeout")


async def online(run: Run) -> None:
    page = run.page
    await page.goto(UI + "/", wait_until="networkidle")
    await page.get_by_text("专家", exact=True).first.click()
    await page.get_by_text("在线专家", exact=True).first.click()
    await page.wait_for_timeout(4000)
    await run.shot("online-experts")


async def teams(run: Run) -> None:
    """The saved team in the 在线专家 tab's 专家团 view (team-saved.png) and as a native 专家团."""
    page = run.page
    await page.goto(UI + "/", wait_until="networkidle")
    await page.get_by_text("专家", exact=True).first.click()
    await page.get_by_text("在线专家", exact=True).first.click()
    await page.wait_for_timeout(2500)
    frame = next(f for f in page.frames if "application-plugins/expert-bus" in f.url)
    await frame.get_by_text("专家团", exact=True).first.click()
    await page.wait_for_timeout(1500)
    await frame.locator("[data-testid^=team-]").first.click()
    await page.wait_for_timeout(1500)
    await run.shot("team-saved-drawer")
    await click_text_in(page, "我的专家", min_x=100, max_y=200)
    await page.wait_for_timeout(800)
    await click_text_in(page, "专家团", min_x=100, max_y=260)
    await page.wait_for_timeout(1500)
    await run.shot("native-groups")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("story", choices=["online", "teams", "story1", "story2", "save", "steps"])
    ap.add_argument("--goal", default="", help="steps: what the user sends")
    ap.add_argument("--name", default="", help="steps: screenshots go to .local/e2e/steps-<name>/")
    ap.add_argument("--session", default="", help="save: the story1 session whose explore card saves the team")
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--pause", action="store_true", help="story1: 暂停 after 查数, 继续 20 s later")
    ap.add_argument("--offline", default="", help="story1: stop this expert after 确认开工 and swap it on the card")
    args = ap.parse_args()
    out = OUT / (f"steps-{args.name}" if args.story == "steps" and args.name else args.story)
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=CHROME, headless=not args.headed,
                                          args=["--no-proxy-server"])
        ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1,
                                        record_video_dir=str(out / "video") if args.record else None,
                                        record_video_size={"width": 1440, "height": 900} if args.record else None)
        page = await ctx.new_page()
        run = Run(page, out)
        try:
            if args.story == "save":
                await save_only(run, args.session)
            elif args.story == "story1":
                await story1(run, pause=args.pause, offline=args.offline)
            elif args.story == "steps":
                await steps_story(run, args.goal or GOAL)
            else:
                await {"online": online, "teams": teams, "story2": story2}[args.story](run)
        finally:
            await ctx.close()
            await browser.close()
    print(json.dumps(run.moments, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
