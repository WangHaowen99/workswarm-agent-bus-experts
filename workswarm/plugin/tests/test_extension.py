"""extension.py against a fake expert-bus service (httpx.MockTransport) and a fake channel.

    .venv/bin/python -m pytest workswarm/plugin/tests -q
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from devgateway import Channel, load_extension  # noqa: E402

ext = load_extension()


class FakeWs:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))


def plugin_with(routes: dict[tuple[str, str], object]) -> tuple[object, Channel, list]:
    seen: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = routes.get((req.method, req.url.path))
        if body is None:
            return httpx.Response(404, json={"detail": "not found"})
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, json=body)

    plugin = ext.ExpertBusPlugin()
    plugin._http = httpx.AsyncClient(base_url=ext.API, transport=httpx.MockTransport(handle))
    channel = Channel()
    plugin._channel = channel
    plugin._ensure_tasks = lambda: None  # no background tasks unless a test starts them
    plugin.bind_web_channel(channel, None)
    return plugin, channel, seen


async def call(channel: Channel, method: str, params: dict) -> dict:
    ws = FakeWs()
    await channel.methods["plugin.expert_bus." + method](ws, "r1", params, None)
    return ws.frames[-1]


def test_contributions_rail_and_agent_management_tab():
    navs = [(c.nav_key, c.title, c.entrypoint) for c in ext.ExpertBusPlugin().frontend_contributions()]
    assert navs == [("app:expert-bus", "在线专家", "index.html"),
                    ("agent-management:expert-bus", "在线专家", "index.html?embed=1")]


def test_snapshot_combines_three_reads():
    _, channel, _ = plugin_with({("GET", "/api/overview"): {"machines": 1}, ("GET", "/api/machines"): [],
                                 ("GET", "/api/experts"): [{"agent_id": "material"}]})
    res = asyncio.run(call(channel, "snapshot", {}))
    assert res["ok"] and res["payload"] == {"overview": {"machines": 1}, "machines": [], "experts": [{"agent_id": "material"}]}


@pytest.mark.parametrize("params", [{"agent_id": "../x", "machine_id": "m", "count": 1},
                                    {"agent_id": "material", "machine_id": "m", "count": 0},
                                    {"agent_id": "material", "machine_id": "m/..", "count": 1},
                                    {"agent_id": "material", "machine_id": "m", "count": True}])
def test_launch_rejects_bad_input_before_calling_the_service(params):
    _, channel, seen = plugin_with({})
    res = asyncio.run(call(channel, "launch", params))
    assert not res["ok"] and res["code"] == "BAD_REQUEST" and not seen


def test_launch_posts_and_relays_service_errors():
    _, channel, seen = plugin_with({("POST", "/api/launch"): {"job_id": "j1"}})
    res = asyncio.run(call(channel, "launch", {"agent_id": "material", "machine_id": "mac-local", "count": 2}))
    assert res["payload"] == {"job_id": "j1"}
    assert json.loads(seen[0].content) == {"agent_id": "material", "machine_id": "mac-local", "count": 2}
    _, channel, _ = plugin_with({("POST", "/api/connect"): httpx.Response(502, json={"detail": "读不到 agent card"})})
    res = asyncio.run(call(channel, "connect", {"url": "http://10.0.0.2:19101/.well-known/agent-card.json"}))
    assert not res["ok"] and res["error"] == "读不到 agent card" and res["code"] == "HTTP_502"
    res = asyncio.run(call(channel, "connect", {"url": "file:///etc/passwd"}))
    assert res["code"] == "BAD_REQUEST"


def test_presence_normalizes_service_and_experts_shapes():
    assert ext.normalize_presence([{"member_name": "chart", "online": True, "instances": 2, "machine": "sz-03"}]) == {
        "chart": {"member_name": "chart", "online": True, "instances": 2, "machine": "sz-03"}}
    got = ext.normalize_presence([{"agent_id": "writer", "online": 1, "instances": [
        {"machine": "sh-02", "online": True}, {"machine": "sz-03", "online": False}]}])
    assert got["writer"] == {"member_name": "writer", "online": True, "instances": 1, "machine": "sh-02"}
    assert ext.normalize_presence([{"member_name": "x", "online": False, "instances": 0, "machine": "m"}])["x"]["machine"] == ""


def test_presence_broadcasts_only_changes_and_falls_back_to_experts():
    routes = {("GET", "/api/presence"): [{"member_name": "chart", "online": True, "instances": 1, "machine": "sz-03"}]}
    plugin, channel, _ = plugin_with(routes)
    asyncio.run(plugin._poll_presence(broadcast=True))
    asyncio.run(plugin._poll_presence(broadcast=True))
    assert channel.events == [("team.member.presence", {"member_name": "chart", "online": True, "instances": 1, "machine": "sz-03"})]
    routes[("GET", "/api/presence")] = []
    asyncio.run(plugin._poll_presence(broadcast=True))
    assert channel.events[-1] == ("team.member.presence", {"member_name": "chart", "online": False, "instances": 0, "machine": ""})
    plugin, channel, _ = plugin_with({("GET", "/api/experts"): [{"agent_id": "material", "online": 0, "instances": []}]})
    asyncio.run(plugin._poll_presence(broadcast=True))
    assert channel.events == [("team.member.presence", {"member_name": "material", "online": False, "instances": 0, "machine": ""})]


def test_sse_relay_forwards_page_kinds_only():
    stream = (b": hello\n\n"
              b"id: 1\nevent: launch.phase\ndata: {\"job_id\": \"j1\", \"phase\": \"spawning\"}\n\n"
              b"id: 2\nevent: explore.event\ndata: {\"run_id\": \"r\"}\n\n"
              b"id: 3\nevent: instance.online\ndata: {\"agent_id\": \"chart\"}\n\n")
    plugin, channel, _ = plugin_with({("GET", "/api/events"): httpx.Response(200, content=stream,
                                                                            headers={"content-type": "text/event-stream"})})

    async def run() -> None:
        task = asyncio.create_task(plugin._relay_events())
        for _ in range(50):
            await asyncio.sleep(0.01)
            if len(channel.events) >= 2:
                break
        task.cancel()

    asyncio.run(run())
    assert channel.events[:2] == [("expert_bus.event", {"kind": "launch.phase", "data": {"job_id": "j1", "phase": "spawning"}}),
                                  ("expert_bus.event", {"kind": "instance.online", "data": {"agent_id": "chart"}})]
    assert plugin._presence_kick.is_set()
