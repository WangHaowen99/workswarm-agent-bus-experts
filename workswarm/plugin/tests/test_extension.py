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


def test_contributions_are_one_agent_management_tab():
    navs = [(c.nav_key, c.title, c.entrypoint) for c in ext.ExpertBusPlugin().frontend_contributions()]
    assert navs == [("agent-management:expert-bus", "在线专家", "index.html?embed=1")]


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


def test_new_clients_get_the_presence_snapshot_once():
    routes = {("GET", "/api/presence"): [{"member_name": "chart", "online": True, "instances": 1, "machine": "m"},
                                         {"member_name": "writer", "online": False, "instances": 0, "machine": ""}]}
    plugin, channel, _ = plugin_with(routes)
    early = FakeWs()
    channel.clients.add(early)

    async def run() -> None:
        await plugin._poll_presence(broadcast=True)
        await plugin._greet_new_clients()
        late = FakeWs()
        channel.clients.add(late)
        await plugin._poll_presence(broadcast=True)  # nothing changed: no broadcast
        await plugin._greet_new_clients()
        assert [f["payload"]["member_name"] for f in late.frames] == ["chart", "writer"]

    asyncio.run(run())
    # the early client saw the broadcast and one snapshot, not a second copy
    assert [f["payload"]["member_name"] for f in early.frames] == ["chart", "writer", "chart", "writer"]


def test_native_group_package_binds_team_and_member_env(tmp_path):
    ng = ext.native_groups
    team = {"id": "team-1a2b3c4d", "name": "年报经营分析团", "description": "查数、分析、图表、写作、核验、主编。",
            "created_at": "2026-11-20T10:00:00Z",
            "stations": [{"station": "查数", "members": [{"agent_id": "material", "display_name": "资料专家", "avatar": "Team-2"}]},
                         {"station": "分析", "members": [{"agent_id": "finance-analyst", "display_name": "财务分析专家",
                                                          "avatar": "Team-3"}]}]}
    experts = {"material": {"description": "查指标并给出页码。"}}
    img = ext.HERE / "avatars"
    pkg, digest = ng.build(team, experts, img, tmp_path)
    assert pkg.name == "eb-team-1a2b3c4d"
    manifest = json.loads((pkg / "manifest.json").read_text())
    # leader only: WorkSwarm would pre-register member templates before the readiness check
    assert manifest["agents"] == ["leader"] and manifest["display_name"]["zh"] == "年报经营分析团"
    assert "资料专家" in (pkg / "agents" / "leader" / "AGENT.md").read_text()
    full, _ = ng.build(team, experts, img, tmp_path / "full", with_members=True)
    assert json.loads((full / "manifest.json").read_text())["agents"] == ["leader", "material", "finance-analyst"]
    member = json.loads((full / "agents" / "material" / "manifest.json").read_text())
    assert member["runtime"] == {"provider_name": "agentbus", "config": {"env": {"EXPERT_AGENT_ID": "material"}}}
    assert member["description"] == "查数工位：查指标并给出页码。"
    assert 'check_team(team="team-1a2b3c4d", goal=' in (pkg / "agents" / "leader" / "AGENT.md").read_text()
    assert not (full / "agents" / "material" / "AGENT.md").exists() and not (pkg / "agents" / "material").exists()
    assert ng.installed(tmp_path) == {"eb-team-1a2b3c4d": ("team-1a2b3c4d", digest)}
    assert ng.build(team, experts, img, tmp_path)[1] == digest  # stable: an unchanged team is not reinstalled
    twin = {**team, "id": "team-9999ffff", "created_at": "2026-11-21T10:00:00Z"}
    assert ng.display_names([twin, team]) == {"team-1a2b3c4d": "年报经营分析团", "team-9999ffff": "年报经营分析团 · ffff"}
