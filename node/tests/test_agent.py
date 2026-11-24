"""Node agent against a fake service and a fake expert host (real subprocesses, no network)."""
from __future__ import annotations

import asyncio
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent as node  # noqa: E402

pytestmark = pytest.mark.anyio

FAKE_HOST = textwrap.dedent('''
    import json, signal, sys, time
    args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    role = args["--role"]
    def say(state, **kw):
        print(json.dumps({"agent": "demo-expert" if role == "demo" else role, "state": state, **kw}), flush=True)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    say("starting", port=int(args["--port"]), machine=args["--machine"])
    if role == "crash":
        print("RuntimeError: model endpoint missing", file=sys.stderr, flush=True)
        sys.exit(1)
    time.sleep(0.3)
    say("serving", url="http://x")
    time.sleep(0.3)
    say("registered", instance_id="i-" + args["--port"])
    time.sleep(0.3)
    while not stop:
        say("heartbeat", instance_id="i-" + args["--port"])
        time.sleep(0.3)
    say("deregistered", instance_id="i-" + args["--port"])
''')
# A host that dies without deregistering (killed, crashed after it registered).
FAKE_HOST = FAKE_HOST.replace('signal.signal(signal.SIGTERM, lambda *_: stop.append(1))',
                              'signal.signal(signal.SIGTERM, lambda *_: stop.append(1))\n'
                              'if role == "doomed": signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))')

ROLES = 'ROLE_MODULES = {"demo": "x", "chart": "x", "crash": "x", "doomed": "x"}\n' \
        'class R:\n    def __init__(self, a): self.agent_id = a\n' \
        'def load_role(k, c=None):\n    return R("demo-expert" if k == "demo" else k)\n'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def experts(tmp_path: Path) -> Path:
    pkg = tmp_path / "experts" / "expertbus_expert"
    (pkg / "roles").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "host.py").write_text(FAKE_HOST)
    (pkg / "roles" / "__init__.py").write_text(ROLES)
    return tmp_path / "experts"


class FakeService:
    def __init__(self) -> None:
        self.commands: list[dict[str, Any]] = []
        self.beats: list[dict[str, Any]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.deleted: list[tuple[str, str]] = []  # RDC: (agent_id, instance_id) deregistered by the node agent
        self.log: list[str] = []  # RDC deletions and host registrations, in order
        self.down = False
        self.rdc_down = False
        self.app = FastAPI()

        @self.app.delete("/v2/agents/{agent_id}/instances/{instance_id}")
        async def deregister(agent_id: str, instance_id: str) -> Any:
            if self.rdc_down:
                from fastapi import HTTPException
                raise HTTPException(503)
            self.deleted.append((agent_id, instance_id))
            self.log.append(f"delete {instance_id}")
            return {}

        @self.app.post("/api/nodes/heartbeat")
        async def hb(body: dict[str, Any]) -> Any:
            if self.down:
                from fastapi import HTTPException
                raise HTTPException(503)
            self.beats.append(body)
            out, self.commands = self.commands, []
            return {"commands": out}

        @self.app.post("/api/nodes/{node_id}/jobs/{job_id}/events")
        async def ev(node_id: str, job_id: str, body: dict[str, Any]) -> Any:
            if self.down:
                from fastapi import HTTPException
                raise HTTPException(503)
            self.events.append((job_id, body))
            return {"ok": True}

    def phases(self, job_id: str) -> list[str]:
        return [b["phase"] for j, b in self.events if j == job_id]


def make_agent(experts: Path, tmp_path: Path, svc: FakeService, ports: str = "19401-19420") -> node.NodeAgent:
    bus = tmp_path / "expert.json"
    if not bus.exists():  # RDC is the fake service too (one ASGI app answers every host)
        bus.write_text('{"rdc_url": "http://rdc", "registry_token": "t", "tenant": "expert-bus"}')
    args = node.parse_args(["--name", "mac-test", "--service", "http://svc", "--bus", str(tmp_path / "expert.json"),
                            "--experts-dir", str(experts), "--python", sys.executable, "--ports", ports,
                            "--state-dir", str(tmp_path / "node"), "--launch-timeout", "20"])
    return node.NodeAgent(args, transport=httpx.ASGITransport(svc.app))


async def until(agent: node.NodeAgent, cond, timeout: float = 15.0) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        agent.check_children()
        await agent.flush()
        if cond():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("condition not met in time")


def test_host_lines_map_to_phases():
    c = node.Child(job_id="j", role="demo", agent_id="demo", port=1, state="spawning")
    assert node.advance(c, {"agent": "demo-expert", "state": "starting"}) == "loading"
    assert c.agent_id == "demo-expert"
    assert node.advance(c, {"state": "serving"}) == "registering"
    assert node.advance(c, {"state": "registered", "instance_id": "i-1"}) == "heartbeat" and c.instance_id == "i-1"
    assert node.advance(c, {"state": "registry_error"}) is None
    assert node.advance(c, {"state": "heartbeat", "instance_id": "i-1"}) == "online" and c.last_heartbeat_at
    assert node.advance(c, {"state": "heartbeat"}) is None  # already online
    assert node.advance(c, {"state": "starting"}) is None  # never goes backwards


def test_job_phase_is_the_slowest_live_instance():
    mk = lambda s: node.Child(job_id="j", role="r", agent_id="a", port=1, state=s)  # noqa: E731
    assert node.job_phase([mk("online"), mk("loading")]) == "loading"
    assert node.job_phase([mk("online"), mk("failed")]) == "online"
    assert node.job_phase([mk("failed"), mk("failed")]) == "failed"


async def test_launch_reaches_online_then_stop(experts, tmp_path):
    svc = FakeService()
    agent = make_agent(experts, tmp_path, svc)
    svc.commands = [{"id": "job-1", "kind": "launch", "agent_id": "demo", "port": 19401, "ports": [19401], "count": 1}]
    await agent.tick()
    await until(agent, lambda: "online" in svc.phases("job-1"))
    assert svc.phases("job-1") == ["queued", "spawning", "loading", "registering", "heartbeat", "online"]
    details = dict((b["phase"], b["detail"]) for j, b in svc.events)
    assert "i-19401" in details["heartbeat"] and "pid" in details["spawning"]
    await agent.tick()
    inst = svc.beats[-1]["instances"][0]
    assert inst["agent_id"] == "demo-expert" and inst["instance_id"] == "i-19401" and inst["state"] == "online"
    assert inst["port"] == 19401 and inst["last_heartbeat_at"] > 0
    assert svc.beats[-1]["name"] == "mac-test" and "cpu" in svc.beats[-1]
    # the host got the contract's arguments
    log = Path(agent.children[0].out_path).read_text()
    assert '"machine": "mac-test"' in log
    svc.commands = [{"id": "stop-1", "kind": "stop", "agent_id": "demo-expert", "port": None, "count": 0}]
    await agent.tick()
    await until(agent, lambda: agent.children[0].state == "offline")
    await agent.tick()
    assert svc.beats[-1]["instances"][0]["state"] == "offline"


async def test_failed_launch_reports_detail(experts, tmp_path):
    svc = FakeService()
    agent = make_agent(experts, tmp_path, svc)
    svc.commands = [{"id": "job-2", "kind": "launch", "agent_id": "crash", "port": 19402, "count": 1}]
    await agent.tick()
    await until(agent, lambda: "failed" in svc.phases("job-2"))
    phases = svc.phases("job-2")
    assert phases[:2] == ["queued", "spawning"] and phases[-1] == "failed"
    failed = [b for j, b in svc.events if j == "job-2" and b["phase"] == "failed"][0]
    assert "model endpoint missing" in failed["detail"]


async def test_events_survive_service_outage_and_agent_restart(experts, tmp_path):
    svc = FakeService()
    agent = make_agent(experts, tmp_path, svc)
    svc.commands = [{"id": "job-3", "kind": "launch", "agent_id": "chart", "port": 19403, "count": 1}]
    await agent.tick()
    svc.down = True  # service restarts while the expert comes up
    await asyncio.sleep(1.5)
    agent.check_children()
    await agent.flush()
    assert agent.outbox  # undelivered, kept
    svc.down = False
    await until(agent, lambda: "online" in svc.phases("job-3"))
    assert svc.phases("job-3") == ["queued", "spawning", "loading", "registering", "heartbeat", "online"]
    pid = agent.children[0].pid
    # a new agent process re-adopts the running expert from the state file
    agent.save()
    again = make_agent(experts, tmp_path, svc)
    again.adopt()
    assert [(c.pid, c.state, c.instance_id) for c in again.children] == [(pid, "online", "i-19403")]
    node.terminate(pid)
    await until(again, lambda: again.children[0].state == "offline")


async def test_port_conflict_moves_to_next_free(experts, tmp_path):
    import socket
    busy = socket.socket()
    busy.bind(("0.0.0.0", 19411))
    busy.listen()
    try:
        svc = FakeService()
        agent = make_agent(experts, tmp_path, svc, ports="19411-19413")
        assert agent.pick_ports([19411], 2) == [19412, 19413]
        with pytest.raises(RuntimeError):
            agent.pick_ports([], 3)
    finally:
        busy.close()


async def test_a_stopped_instance_is_deregistered_by_the_agent_too(experts, tmp_path):
    svc = FakeService()
    agent = make_agent(experts, tmp_path, svc)
    svc.commands = [{"id": "job-5", "kind": "launch", "agent_id": "demo", "port": 19405, "count": 1}]
    await agent.tick()
    await until(agent, lambda: "online" in svc.phases("job-5"))
    assert agent.registered == {"19405": {"agent_id": "demo-expert", "instance_id": "i-19405"}}
    svc.commands = [{"id": "stop-5", "kind": "stop", "agent_id": "demo-expert", "port": None, "count": 0}]
    await agent.tick()
    await until(agent, lambda: agent.children[0].state == "offline")
    await agent.deregister_pending()
    # the host deregistered itself on SIGTERM; the agent removes it explicitly as well (RDC answers 404 or 204)
    assert svc.deleted == [("demo-expert", "i-19405")] and agent.registered == {} and agent.unregister == []


async def test_an_instance_gone_without_deregistering_is_removed_from_rdc(experts, tmp_path):
    svc = FakeService()
    agent = make_agent(experts, tmp_path, svc)
    svc.commands = [{"id": "job-6", "kind": "launch", "agent_id": "doomed", "port": 19406, "count": 1}]
    await agent.tick()
    await until(agent, lambda: "online" in svc.phases("job-6"))
    svc.rdc_down = True  # RDC unreachable when the expert dies: the removal waits, and survives a restart
    node.terminate(agent.children[0].pid)  # this host exits on SIGTERM without deregistering
    await until(agent, lambda: agent.children[0].state == "offline")
    assert not agent.children[0].deregistered
    await agent.deregister_pending()
    assert svc.deleted == [] and agent.unregister[0]["instance_id"] == "i-19406"
    agent.save()
    again = make_agent(experts, tmp_path, svc)
    again.adopt()
    assert again.registered == {"19406": {"agent_id": "doomed", "instance_id": "i-19406"}}
    svc.rdc_down = False
    await again.deregister_pending()
    assert svc.deleted == [("doomed", "i-19406")] and again.registered == {} and again.unregister == []


async def test_a_port_is_cleared_of_its_old_registration_before_a_new_instance(experts, tmp_path):
    svc = FakeService()
    agent = make_agent(experts, tmp_path, svc)
    # left by an expert of another family that died on this port while nobody could reach RDC
    agent.registered["19407"] = {"agent_id": "capital-analyst", "instance_id": "i-old"}
    svc.commands = [{"id": "job-7", "kind": "launch", "agent_id": "demo", "port": 19407, "ports": [19407], "count": 1}]
    await agent.tick()
    assert svc.deleted == [("capital-analyst", "i-old")]  # before the new instance even started
    await until(agent, lambda: "online" in svc.phases("job-7"))
    assert agent.registered == {"19407": {"agent_id": "demo-expert", "instance_id": "i-19407"}}
    node.terminate(agent.children[0].pid)
    await until(agent, lambda: agent.children[0].state == "offline")
