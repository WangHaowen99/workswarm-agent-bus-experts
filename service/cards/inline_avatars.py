"""Inline the WorkSwarm avatars into the MCP App cards as 64 px PNG data URIs.

The cards are single files rendered in a sandboxed iframe whose CSP only lets
them reach the expert-bus service, so images travel inside the HTML. The
avatars (workswarm/plugin/app/public/img, 128 px PNGs rasterized from WorkSwarm's
src/assets SVGs) are downscaled to 64 px (2x the largest card avatar), which
keeps each card near 60 KB.

Rewrites the text between /*avatars:begin*/ and /*avatars:end*/ in
explore.html and readiness.html. Needs Playwright with a Chromium/Chrome:

    /tmp/pwvenv/bin/python service/cards/inline_avatars.py [--chrome PATH]
"""
from __future__ import annotations

import argparse
import base64
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
IMG_DIR = HERE.parents[1] / "workswarm" / "plugin" / "app" / "public" / "img"
NAMES = ("Team-2", "Team-3", "Team-4", "Team-5", "Team-6", "teamleader", "user-in-team")
CARDS = ("explore.html", "readiness.html")
SIZE = 64
MARK = re.compile(r"/\*avatars:begin\*/.*?/\*avatars:end\*/", re.S)


def rasterize(chrome: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chrome) if chrome else p.chromium.launch()
        page = browser.new_page(viewport={"width": SIZE, "height": SIZE})
        for name in NAMES:
            img = base64.b64encode((IMG_DIR / f"{name}.png").read_bytes()).decode()
            page.set_content(f'<body style="margin:0;background:transparent"><img id="a" width="{SIZE}" height="{SIZE}" '
                             f'src="data:image/png;base64,{img}"></body>')
            page.wait_for_function("document.getElementById('a').complete")
            png = page.locator("#a").screenshot(omit_background=True)
            out[name] = "data:image/png;base64," + base64.b64encode(png).decode()
        browser.close()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chrome", help="Chrome/Chromium executable (default: Playwright's)")
    args = ap.parse_args()
    avatars = rasterize(args.chrome)
    block = "/*avatars:begin*/const AV = " + json.dumps(avatars, separators=(",", ":")) + ";/*avatars:end*/"
    for card in CARDS:
        path = HERE / card
        text = path.read_text(encoding="utf-8")
        if not MARK.search(text):
            raise SystemExit(f"{card}: avatar markers missing")
        path.write_text(MARK.sub(lambda _: block, text, count=1), encoding="utf-8")
        print(f"{card}: {path.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
