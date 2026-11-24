"""HTTP surface (§4, §5) and MCP tools (§6) through the real FastAPI app."""
from __future__ import annotations

import json

import httpx
import pytest
from mcp import Client

from conftest import seed_team_market
from expertbus_service.app import create_app
from expertbus_service.mcp_app import build_mcp

pytestmark = pytest.mark.anyio


@pytest.fixture
def client(services):
    app = create_app(services.settings, services=services, poll=False)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:18300")


def node_body(instances=()):
    return {"node_id": "mac-local", "name": "mac-local", "address": "10.0.0.2", "region": "lab", "cpu": 12.5,
            "mem": 40.0, "latency_ms": 3.2, "instances": list(instances)}


async def test_launch_phases_through_node_protocol(services, client, events):
    r = await client.post("/api/launch", json={"agent_id": "chart", "machine_id": "mac-local", "count": 1})
    assert r.status_code == 404  # no node yet
    r = await client.post("/api/nodes/heartbeat", json=node_body())
    assert r.json() == {"commands": []}
    job_id = (await client.post("/api/launch", json={"agent_id": "chart", "machine_id": "mac-local"})).json()["job_id"]
    cmds = (await client.post("/api/nodes/heartbeat", json=node_body())).json()["commands"]
    assert cmds == [{"id": job_id, "kind": "launch", "agent_id": "chart", "port": 19101, "ports": [19101], "count": 1}]
    assert (await client.post("/api/nodes/heartbeat", json=node_body())).json()["commands"] == []  # delivered once
    for phase in ("queued", "spawning", "loading", "registering", "heartbeat", "online"):
        r = await client.post(f"/api/nodes/mac-local/jobs/{job_id}/events", json={"phase": phase, "detail": phase})
        assert r.status_code == 200
    job = (await client.get(f"/api/launch/{job_id}")).json()
    assert [p["phase"] for p in job["phases"]] == ["queued", "spawning", "loading", "registering", "heartbeat", "online"]
    assert job["state"] == "online" and job["phases"][0]["at"].endswith("Z")
    assert [e["phase"] for e in events.kinds("launch.phase")][-1] == "online"
    bad = await client.post(f"/api/nodes/mac-local/jobs/{job_id}/events", json={"phase": "dancing"})
    assert bad.status_code == 400
    # a second launch avoids the port the node now reports
    await client.post("/api/nodes/heartbeat", json=node_body(
        [{"agent_id": "chart", "instance_id": "i-9", "port": 19101, "pid": 1, "state": "online"}]))
    job2 = (await client.post("/api/launch", json={"agent_id": "chart", "machine_id": "mac-local", "count": 2})).json()
    cmds = (await client.post("/api/nodes/heartbeat", json=node_body())).json()["commands"]
    assert cmds[0]["id"] == job2["job_id"] and cmds[0]["ports"] == [19102, 19103]


async def test_machines_join_node_reports_with_rdc(services, rdc, client):
    seed_team_market(rdc)
    await services.registry.poll_once()
    await client.post("/api/nodes/heartbeat", json=node_body([
        {"agent_id": "chart", "instance_id": "i-chart-1", "port": 19101, "pid": 11, "state": "online"},
        {"agent_id": "writer", "instance_id": "", "port": 19102, "pid": 12, "state": "loading"},
    ]))
    machines = (await client.get("/api/machines")).json()
    local = next(m for m in machines if m["id"] == "mac-local")
    assert local["connected"] and local["cpu"] == 12.5 and local["address"] == "10.0.0.2"
    states = {(i["agent_id"], i["state"]) for i in local["instances"]}
    assert ("chart", "online") in states and ("writer", "loading") in states
    assert ("material", "online") in states  # in RDC with region mac-local, not reported by the node
    gpu = next(m for m in machines if m["id"] == "gpu-1")
    assert not gpu["connected"] and gpu["instances"][0]["agent_id"] == "finance-analyst"
    ov = (await client.get("/api/overview")).json()
    assert ov["bus"] == {"status": "running", "heartbeat_interval_s": 8.0}
    assert ov["instances_online"] == 9 and ov["expert_types_online"] == 8 and ov["machines"] == 2
    assert len(ov["heartbeat"]) == 120


async def test_experts_presence_resolve_activity(services, rdc, client):
    seed_team_market(rdc)
    await services.registry.poll_once()
    experts = (await client.get("/api/experts")).json()
    assert [e["agent_id"] for e in experts][:3] == ["material", "finance-analyst", "fin-insight"]
    fa = (await client.get("/api/experts/finance-analyst")).json()
    assert fa["online"] == 2 and fa["stations"] == ["分析"] and fa["tasks"][0]["name"] == "财务分析"
    assert (await client.get("/api/experts/nobody")).status_code == 404
    r = await client.post("/api/activity", json={"instance_id": "i-finance-analyst-1", "busy": True,
                                                 "session_id": "s1", "task_title": "工行年报"})
    assert r.json() == {"ok": True}
    fa = (await client.get("/api/experts/finance-analyst")).json()
    assert fa["load"] == 0.5
    busy = next(i for i in fa["instances"] if i["instance_id"] == "i-finance-analyst-1")
    assert busy["current"] == {"session_id": "s1", "task_title": "工行年报"}
    res = (await client.get("/api/resolve/finance-analyst")).json()
    assert res["online"] == 2
    vis = next(p for p in (await client.get("/api/presence")).json() if p["member_name"] == "visualizer")
    assert vis == {"member_name": "visualizer", "online": False, "instances": 0, "machine": ""}


async def test_explore_team_check_endpoints(services, rdc, gateway, client):
    seed_team_market(rdc)
    gateway.answers = {"finance-analyst": "3658.6 8.9%", "fin-insight": "?"}
    await services.registry.poll_once()
    run_id = (await client.post("/api/explore", json={"goal": "年报"})).json()["run_id"]
    await services.explore.wait(run_id, timeout=10)
    view = (await client.get(f"/api/explore/{run_id}")).json()
    assert view["state"] == "done" and len(view["stations"]) == 6 and view["roster"]
    team = (await client.post("/api/teams", json={"run_id": run_id, "name": "年报团"})).json()
    assert team["source"] == "loop-forest" and team["stations"][0]["station"] == "查数"
    listed = (await client.get("/api/teams")).json()[0]
    assert listed["id"] == team["id"]
    # the detail page draws the graph the roster gets: six stations plus the three branch rows
    rows = {r["key"]: r for r in listed["graph"]["rows"]}
    assert list(rows) == ["data", "ana", "chart", "draft", "check", "revise", "recheck", "review", "final"]
    assert rows["revise"]["cond"] and not rows["revise"]["active"] and rows["final"]["nodes"][0]["state"] == "pending"
    assert (await client.get(f"/api/teams/{team['id']}")).json()["graph"] == listed["graph"]
    check_id = (await client.post(f"/api/teams/{team['id']}/check")).json()["check_id"]
    await services.checks.wait(check_id, timeout=5)
    chk = (await client.get(f"/api/checks/{check_id}")).json()
    assert chk["state"] == "done" and {m["status"] for s in chk["stations"] for m in s["members"]} == {"ready"}
    r = await client.post(f"/api/checks/{check_id}/apply", json={"mode": "sometimes"})
    assert r.status_code == 409
    assert (await client.post(f"/api/checks/{check_id}/apply", json={"mode": "once"})).json()["ok"]
    assert (await client.delete(f"/api/teams/{team['id']}")).json() == {"ok": True}
    assert (await client.get(f"/api/teams/{team['id']}")).status_code == 404


async def test_events_stream_is_sse(services):
    gen = services.bus.sse({"instance"})
    assert (await gen.__anext__()).startswith(":")
    services.bus.publish("launch.phase", {"phase": "queued"})
    services.bus.publish("instance.online", {"agent_id": "chart"})
    frame = await gen.__anext__()
    assert frame.startswith("id: 2\nevent: instance.online\ndata: ")
    assert json.loads(frame.split("data: ", 1)[1])["agent_id"] == "chart"
    await gen.aclose()


async def test_card_csp_allows_a_public_url_under_a_path(services):
    # Behind one port the service sits under a path; the cards fetch <public_url>/api/..., and a CSP source
    # with a path matches only that exact path, so the CSP names the origin while the cards keep the path.
    services.settings.public_url = "http://127.0.0.1:5196/eb/"
    async with Client(build_mcp(services)) as c:
        card = (await c.read_resource("ui://expert-bus/explore")).contents[0]
    assert card.meta["ui"]["csp"] == {"connectDomains": ["http://127.0.0.1:5196"],
                                      "resourceDomains": ["http://127.0.0.1:5196"]}
    assert '<meta name="expert-bus-base" content="http://127.0.0.1:5196/eb">' in card.text


async def test_mcp_tools_and_cards(services, rdc, gateway, tmp_path):
    seed_team_market(rdc)
    gateway.answers = {"finance-analyst": "3658.6 8.9%", "fin-insight": "?"}
    await services.registry.poll_once()
    server = build_mcp(services)
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert set(tools) == {"explore_team", "wait_team", "save_team", "check_team", "wait_check", "apply_check",
                              "start_plan"}
        assert tools["explore_team"].meta["ui"]["resourceUri"] == "ui://expert-bus/explore"
        assert tools["check_team"].meta["ui"]["resourceUri"] == "ui://expert-bus/readiness"
        assert tools["save_team"].meta["ui"]["visibility"] == ["model", "app"]
        assert tools["apply_check"].meta["ui"]["visibility"] == ["model", "app"]
        card = (await c.read_resource("ui://expert-bus/explore")).contents[0]
        assert card.mime_type == "text/html;profile=mcp-app"
        assert card.meta["ui"]["csp"]["connectDomains"] == ["http://127.0.0.1:18300"]
        assert "尚未构建" in card.text and '<meta name="expert-bus-base"' in card.text
        (tmp_path / "cards").mkdir()
        (tmp_path / "cards" / "readiness.html").write_text("<html><head></head><body>ok</body></html>")
        ready = (await c.read_resource("ui://expert-bus/readiness")).contents[0].text
        assert ready.startswith('<html><head><meta name="expert-bus-base"') and "ok" in ready
        # the graph part goes where the card marks it, re-read on every request like the card itself
        (tmp_path / "cards" / "explore.html").write_text("<html><head></head><body>x<!--graph-part--></body></html>")
        (tmp_path / "cards" / "graph.part.html").write_text("<script>window.EBGraph = {};</script>")
        explore = (await c.read_resource("ui://expert-bus/explore")).contents[0].text
        assert "x<script>window.EBGraph = {};</script></body>" in explore and "graph-part" not in explore

        res = await c.call_tool("explore_team", {"goal": "工行 2025 年报解读"})
        run_id = res.structured_content["run_id"]
        assert res.meta["ui"]["resourceUri"] == "ui://expert-bus/explore"
        res = await c.call_tool("wait_team", {"run_id": run_id})
        roster = res.structured_content["roster"]
        assert ("分析", "finance-analyst") in {(r["station"], r["agent_id"]) for r in roster}
        # the leader gets the graph id, not the tasks: nothing is spawned before the user confirms
        plan_id = res.structured_content["plan_id"]
        data = json.loads(res.content[0].text)
        assert "spawn" not in data and "tasks" not in data and "start_plan" in data["next"]
        early = await c.call_tool("start_plan", {"plan_id": plan_id})
        assert early.is_error and "确认开工" in early.content[0].text
        services.plans.confirm(plan_id)
        started = json.loads((await c.call_tool("start_plan", {"plan_id": plan_id})).content[0].text)
        assert all(t["task_id"].startswith(plan_id + "-") for t in started["tasks"])
        assert {s["cli_agent"] for s in started["spawn"]} == {"agentbus"}
        team_id = (await c.call_tool("save_team", {"run_id": run_id, "name": "年报团"})).structured_content["team_id"]
        res = await c.call_tool("check_team", {"team": "年报团"})
        check_id = res.structured_content["check_id"]
        res = await c.call_tool("wait_check", {"check_id": check_id})
        assert res.structured_content["roster"] == roster
        assert res.structured_content["plan_id"] not in (None, plan_id)
        assert (await c.call_tool("apply_check", {"check_id": check_id, "mode": "once"})).structured_content["ok"]
        missing = await c.call_tool("check_team", {"team": "不存在"})
        assert missing.is_error and "年报团" in missing.content[0].text
        assert services.teams.get(team_id)["name"] == "年报团"


async def test_plan_endpoints(services, rdc, gateway, client):
    seed_team_market(rdc)
    gateway.answers = {"finance-analyst": "3658.6 8.9%", "fin-insight": "?"}
    await services.registry.poll_once()
    run_id = (await client.post("/api/explore", json={"goal": "年报"})).json()["run_id"]
    await services.explore.wait(run_id, timeout=10)
    view = (await client.get(f"/api/plans/source/{run_id}")).json()
    pid = view["plan_id"]
    assert view["state"] == "proposed" and view["rows"][0]["key"] == "data"
    first = view["rows"][0]["nodes"][0]
    task_id = f"{pid}-{first['id']}"
    r = (await client.post("/api/claims", json={"task_id": task_id, "member": first["agent_id"], "wait_s": 0})).json()
    assert r["decision"] == "reject" and r["reason"] == "unconfirmed"
    assert (await client.post(f"/api/plans/{pid}/confirm")).json()["state"] == "confirmed"
    r = (await client.post("/api/claims", json={"task_id": task_id, "member": first["agent_id"], "wait_s": 0})).json()
    assert r["decision"] == "run"
    assert (await client.post(f"/api/calls/{r['call_id']}/remote", json={"remote_task_id": "t1"})).json()["ok"]
    out = (await client.post(f"/api/calls/{r['call_id']}/commit", json={"text": "底稿", "elapsed_s": 2})).json()
    assert out["ok"] and out["board"] == []
    r = (await client.post("/api/claims", json={"task_id": task_id, "member": first["agent_id"], "wait_s": 0})).json()
    assert r["decision"] == "reuse" and r["text"] == "底稿"
    assert (await client.post(f"/api/plans/{pid}/approve")).status_code == 409
    assert (await client.post(f"/api/plans/{pid}/teleport")).status_code == 404
    assert (await client.get(f"/api/plans/{pid}/report")).status_code == 404
