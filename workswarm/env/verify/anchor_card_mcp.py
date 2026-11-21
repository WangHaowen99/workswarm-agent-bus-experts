"""Stdio MCP server with one MCP App card that reports member anchors.

Fixture for checking WorkSwarm's avatar fly-in: the card draws three member
avatars and sends `ui/notifications/member-anchors` once the host has
initialized it. Not part of the demo itself.
"""

from mcp.server.fastmcp import FastMCP

CARD_URI = "ui://anchor-demo/card"
MEMBERS = (("material", "资料专家", "#cdeccd"), ("finance-analyst", "财务分析专家", "#fde0c2"), ("chart", "图表专家", "#cfe8f3"))

mcp = FastMCP("anchor-demo")


@mcp.tool(description="Show the candidate expert card (test fixture).", meta={"ui": {"resourceUri": CARD_URI}})
def show_team_card() -> str:
    return "Card shown with candidates: " + ", ".join(name for name, _, _ in MEMBERS)


@mcp.resource(CARD_URI, mime_type="text/html;profile=mcp-app")
def card() -> str:
    people = "".join(
        f'<div class="m" data-name="{name}"><div class="av" style="background:{color}">{label[0]}</div>'
        f"<div>{label}<br><small>@{name}</small></div></div>"
        for name, label, color in MEMBERS
    )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
body{{margin:0;padding:16px;font:14px -apple-system,sans-serif;color:#222}}
.row{{display:flex;gap:28px}} .m{{display:flex;align-items:center;gap:10px}}
.av{{width:40px;height:40px;border-radius:50%;display:grid;place-items:center;font-weight:600}}
small{{color:#888}}
</style></head><body><div class="row">{people}</div>
<script>
const post = (msg) => window.parent.postMessage(msg, '*');
const anchors = () => [...document.querySelectorAll('.m')].map((el) => {{
  const r = el.querySelector('.av').getBoundingClientRect();
  return {{ member_name: el.dataset.name, rect: {{ x: r.left, y: r.top, w: r.width, h: r.height }} }};
}});
window.addEventListener('message', (event) => {{
  const msg = event.data;
  if (!msg || msg.id !== 1 || !msg.result) return;
  post({{ jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {{}} }});
  post({{ jsonrpc: '2.0', method: 'ui/notifications/size-changed', params: {{ width: document.body.scrollWidth, height: document.body.scrollHeight }} }});
  post({{ jsonrpc: '2.0', method: 'ui/notifications/member-anchors', params: {{ members: anchors() }} }});
}});
post({{ jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {{ protocolVersion: '2026-01-26', appInfo: {{ name: 'anchor-demo', version: '0.1.0' }}, appCapabilities: {{}} }} }});
</script></body></html>"""


if __name__ == "__main__":
    mcp.run("stdio")
