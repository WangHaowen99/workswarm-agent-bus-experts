"""Drive the cards and the page on the live expert-bus service (real time, real data).

Side effects on the service: starts one explore run, saves its team as
「UI 检查团」, runs a readiness check (applied as 仅本次), then deletes the team.
With --launch AGENT also starts one instance of AGENT on the first connected
machine through the page's 启动专家 dialog (it keeps running).

    python3 -m http.server 18398 --bind 127.0.0.1 --directory demos/expert-bus &
    .venv/bin/python workswarm/plugin/tests/devgateway.py --port 18397 &
    /tmp/pwvenv/bin/python workswarm/plugin/tests/live_check.py [--launch material]
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request

from playwright.sync_api import sync_playwright

from ui_check import CHROME, OUT, SERVE

SVC = "http://127.0.0.1:18300"
PAGE = "http://127.0.0.1:18397/index.html"
_open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def api(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(SVC + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with _open(req, timeout=15) as r:
        return json.loads(r.read() or b"null")


def shot(page, name: str, selector: str | None = None) -> None:
    (page.locator(selector) if selector else page).screenshot(path=str(OUT / f"live-{name}.png"))
    print("wrote", OUT / f"live-{name}.png")


def cards(b) -> dict:
    """explore card → 保存为专家团 → team in the page → readiness card; returns the saved team."""
    run = api("POST", "/api/explore", {"goal": "编制工行 2025 年报经营分析章节，交付前过数值和引用核验"})["run_id"]
    host = b.new_page(viewport={"width": 560, "height": 560})
    host.goto(f"{SERVE}/.local/ui-check/host-card.html?card=explore&id={run}")
    host.wait_for_timeout(2000)
    shot(host, "explore-2s", "#f")
    host.wait_for_timeout(4000)
    shot(host, "explore-6s", "#f")
    host.wait_for_function("window.__anchors", timeout=240_000)
    host.wait_for_timeout(800)
    shot(host, "explore-done", "#f")
    print("member-anchors:", [m["member_name"] for m in host.evaluate("window.__anchors")["members"]])
    card = host.frames[1]
    card.click("#save")
    card.fill("#nm", "UI 检查团")
    card.click("#ok")
    host.wait_for_function("window.__team && window.__team.id", timeout=15_000)
    host.wait_for_timeout(600)
    shot(host, "explore-saved", "#f")
    team = host.evaluate("window.__team")
    try:
        page = b.new_page(viewport={"width": 1368, "height": 900})
        page.goto(PAGE + "?tab=teams")
        page.wait_for_selector(f"[data-testid=team-{team['id']}]", timeout=15_000)
        page.click(f"[data-testid=team-{team['id']}]")
        page.wait_for_timeout(800)
        shot(page, "teams")
        chk = api("POST", f"/api/teams/{team['id']}/check")["check_id"]
        host.goto(f"{SERVE}/.local/ui-check/host-card.html?card=readiness&id={chk}&team=UI 检查团")
        host.wait_for_timeout(2500)
        shot(host, "readiness-2s", "#f")
        host.wait_for_function("window.__anchors", timeout=240_000)
        host.wait_for_timeout(800)
        shot(host, "readiness-done", "#f")
        if host.frames[1].locator("[data-mode=once]").count():
            host.frames[1].click("[data-mode=once]")
            host.wait_for_function("window.__applied", timeout=15_000)
            host.wait_for_timeout(500)
            shot(host, "readiness-applied", "#f")
    finally:
        api("DELETE", f"/api/teams/{team['id']}")
        print("deleted", team["id"])
    return team


def launch(b, agent: str) -> None:
    page = b.new_page(viewport={"width": 1368, "height": 900})
    page.goto(PAGE)
    page.wait_for_selector("[data-testid=bus]")
    page.wait_for_timeout(1500)
    name = next(e["display_name"] for e in api("GET", "/api/experts") if e["agent_id"] == agent)
    machine = next(m for m in api("GET", "/api/machines") if m["connected"])
    page.click("[data-testid=launch-open]")
    page.click("[data-testid=launch-expert]")
    page.click(f".menu button:has-text('{name}')")
    page.click(f"[data-testid=launch-machine-{machine['id']}]")
    page.wait_for_timeout(400)
    shot(page, "launch-dialog")
    page.click("[data-testid=launch-go]")
    t0 = time.time()
    for k in range(60):
        page.wait_for_timeout(1000)
        if k in (1, 3, 6):
            shot(page, f"launch-{k}s")
        if page.locator("[data-testid=toast]").count():
            page.wait_for_timeout(600)
            shot(page, "launch-online")
            print(f"toast after {time.time() - t0:.1f}s:", page.locator("[data-testid=toast]").first.inner_text())
            return
    shot(page, "launch-timeout")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--launch", help="agent_id to start through the 启动专家 dialog")
    ap.add_argument("--skip-cards", action="store_true", help="only the launch part")
    args = ap.parse_args()
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, args=["--no-proxy-server"])
        try:
            if not args.skip_cards:
                cards(b)
            if args.launch:
                launch(b, args.launch)
        finally:
            b.close()


if __name__ == "__main__":
    main()
