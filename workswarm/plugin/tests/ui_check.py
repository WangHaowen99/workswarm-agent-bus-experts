"""Render the approved mockups and our mock mode at the same timestamps, side by side.

Left = mockup (mockup-team/*.html?rec, window.__seek(t)), right = ours (page or
card with ?mock=1, Playwright's fake clock, clicks at the mockup's click times).
Writes .local/ui-check/<scenario>-<t>.png (side by side) plus the single frames.

    python3 -m http.server 18398 --bind 127.0.0.1 --directory demos/expert-bus &
    /tmp/pwvenv/bin/python workswarm/plugin/tests/ui_check.py [launch drawer teams explore readiness]

The page runs inside .local/ui-check/harness-embed.html (a copy of the mockup's
rail + 专家管理 header around the iframe), served by that http.server.
"""
from __future__ import annotations

import base64
import os
import sys
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[3]           # demos/expert-bus
OUT = ROOT / ".local" / "ui-check"
MOCKUPS = Path(os.environ.get("MOCKUPS", Path.home() / "work/aha-issues/drafts-1120/mockup-team"))
SERVE = os.environ.get("UI_CHECK_URL", "http://127.0.0.1:18398")
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
VIEW = {"width": 1440, "height": 900}
START = 1_795_000_000_000  # fixed wall clock for the fake timers


def mockup(page: Page, name: str, t: float, selector: str | None = None) -> bytes:
    page.goto((MOCKUPS / name).as_uri() + "?rec")
    page.wait_for_load_state("load")
    page.evaluate(f"window.__seek && window.__seek({t})")
    return page.locator(selector).screenshot() if selector else page.screenshot()


class Ours:
    """Our page/card on a fake clock; `at(t)` advances to t seconds after load."""

    def __init__(self, page: Page, url: str, frame: bool) -> None:
        self.page, self.t = page, 0.0
        page.clock.install(time=START)
        page.clock.pause_at(START)
        page.goto(url)
        page.wait_for_load_state("load")
        self.f = page.frames[1] if frame else page.main_frame
        self.f.wait_for_selector("body")
        page.wait_for_timeout(300)  # images decode in real time

    def at(self, t: float) -> None:
        if t > self.t:
            self.page.clock.run_for(int(round((t - self.t) * 1000)))
            self.t = t

    def click(self, selector: str) -> None:
        self.f.evaluate("(s) => document.querySelector(s).click()", selector)


def side_by_side(page: Page, left: bytes, right: bytes, out: Path, scale: float = 1.0) -> None:
    b64 = lambda b: base64.b64encode(b).decode()
    page.set_content(f"""<body style="margin:0;display:flex;align-items:flex-start;gap:12px;background:#d4d4d8;padding:12px;width:max-content">
      <img id="l" src="data:image/png;base64,{b64(left)}"><img id="r" src="data:image/png;base64,{b64(right)}"></body>""")
    page.wait_for_function("document.getElementById('r').complete && document.getElementById('l').complete")
    w, h = page.evaluate("[document.body.scrollWidth, document.body.scrollHeight]")
    page.set_viewport_size({"width": int(w), "height": int(h)})
    page.screenshot(path=str(out))


def save(name: str, left: bytes, right: bytes, util: Page, scale: float = 1.0) -> None:
    (OUT / f"{name}-mockup.png").write_bytes(left)
    (OUT / f"{name}-ours.png").write_bytes(right)
    side_by_side(util, left, right, OUT / f"{name}.png", scale)
    print("wrote", OUT / f"{name}.png")


def launch(b) -> None:
    # launch.html T: click 启动专家 1.6 (dialog in 1.75), pick sz-03 3.2, 启动 4.4 → slot 5.2 … online 10.1
    times = [1.0, 2.4, 3.8, 5.4, 6.3, 7.6, 8.9, 9.7, 10.35, 10.9, 12.0]
    m = b.new_page(viewport=VIEW)
    shots = {t: mockup(m, "launch.html", t) for t in times}
    o = Ours(b.new_page(viewport=VIEW), f"{SERVE}/.local/ui-check/harness-embed.html?mock=1&embed=1", frame=True)
    actions = [(1.75, "[data-testid=launch-open]"), (3.2, "[data-testid=launch-machine-sz-03]"), (4.4, "[data-testid=launch-go]")]
    util = b.new_page()
    for t in times:
        while actions and actions[0][0] <= t:
            at, sel = actions.pop(0)
            o.at(at)
            o.click(sel)
        o.at(t)
        save(f"launch-{t:05.2f}", shots[t], o.page.screenshot(), util, 0.5)


def drawer(b) -> None:
    m = b.new_page(viewport=VIEW)
    m.goto((MOCKUPS / "experts.html").as_uri() + "#detail")
    left = m.screenshot()
    o = Ours(b.new_page(viewport=VIEW), f"{SERVE}/.local/ui-check/harness-embed.html?mock=1&embed=1", frame=True)
    o.at(1.0)
    o.click("[data-testid=expert-capital-analyst]")
    o.at(1.6)
    o.page.wait_for_timeout(500)  # the drawer slides in with a CSS animation (real time)
    save("drawer", left, o.page.screenshot(), b.new_page(), 0.5)


def teams(b) -> None:
    m = b.new_page(viewport=VIEW)
    m.goto((MOCKUPS / "team-saved.html").as_uri())
    left = m.screenshot()
    o = Ours(b.new_page(viewport=VIEW), f"{SERVE}/.local/ui-check/harness-embed.html?mock=1&embed=1&tab=teams", frame=True)
    o.at(1.0)
    o.click("[data-testid=team-team-annual]")
    o.at(1.6)
    o.page.wait_for_timeout(500)
    save("teams", left, o.page.screenshot(), b.new_page(), 0.5)


def card(b, name: str, mock_html: str, selector: str, offset: float, times: list[float], height: int) -> None:
    """The card iframe starts when the host shows it: card time = mockup time - offset."""
    m = b.new_page(viewport=VIEW)
    shots = {t: mockup(m, mock_html, t, selector) for t in times}
    o = Ours(b.new_page(viewport={"width": 514, "height": height}), f"{SERVE}/service/cards/{name}.html?mock=1", frame=False)
    util = b.new_page()
    for t in times:
        o.at(max(0.0, t - offset))
        save(f"{name}-{t:05.2f}", shots[t], o.page.locator(selector).screenshot(), util)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    pick = set(sys.argv[1:]) or {"launch", "drawer", "teams", "explore", "readiness"}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, args=["--no-proxy-server"])
        if "launch" in pick: launch(b)
        if "drawer" in pick: drawer(b)
        if "teams" in pick: teams(b)
        if "explore" in pick:
            card(b, "explore", "discover.html", "#disc", 0.5, [1.2, 2.5, 3.9, 4.25, 4.9, 6.0, 7.4, 9.0], 420)
        if "readiness" in pick:
            card(b, "readiness", "run.html", "#ready", 0.8, [1.2, 1.9, 2.8, 3.4, 4.5, 5.15, 5.4, 6.2], 420)
        b.close()


if __name__ == "__main__":
    main()
