"""Machines (node agents), launch jobs and their phases (contracts §4 /machines, /launch; §5)."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .config import iso
from .events import EventBus
from .registry import Registry

PHASES = ("queued", "spawning", "loading", "registering", "heartbeat", "online")
INSTANCE_STATES = (*PHASES, "offline", "failed")
PORT_BASE = 19101


@dataclass
class Node:
    node_id: str
    name: str
    address: str = ""
    region: str = ""
    cpu: float | None = None
    mem: float | None = None
    latency_ms: float | None = None
    last_seen: float = 0.0
    instances: list[dict[str, Any]] = field(default_factory=list)
    connected: bool = True


@dataclass
class Job:
    job_id: str
    agent_id: str
    machine_id: str
    count: int
    ports: list[int]
    phases: list[dict[str, Any]] = field(default_factory=list)
    state: str = "queued"
    detail: str = ""

    def view(self) -> dict[str, Any]:
        return {"job_id": self.job_id, "agent_id": self.agent_id, "machine_id": self.machine_id, "count": self.count,
                "phases": [dict(p) for p in self.phases], "state": self.state, "detail": self.detail}


class Nodes:
    def __init__(self, bus: EventBus, registry: Registry, timeout: float = 10.0) -> None:
        self.bus = bus
        self.registry = registry
        self.timeout = timeout
        self.nodes: dict[str, Node] = {}
        self.jobs: dict[str, Job] = {}
        self.pending: dict[str, list[dict[str, Any]]] = {}

    # ---- node agent protocol (§5) --------------------------------------------------------------
    def heartbeat(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        node_id = str(body.get("node_id") or body.get("name") or "")
        if not node_id:
            raise ValueError("node_id required")
        node = self.nodes.get(node_id) or Node(node_id=node_id, name=str(body.get("name") or node_id))
        self.nodes[node_id] = node
        node.name = str(body.get("name") or node.name)
        node.address = str(body.get("address") or "")
        node.region = str(body.get("region") or "")
        for k in ("cpu", "mem", "latency_ms"):
            v = body.get(k)
            setattr(node, k, float(v) if isinstance(v, (int, float)) else None)
        node.last_seen, node.connected = time.time(), True
        node.instances = [i for i in body.get("instances") or [] if isinstance(i, dict)]
        for i in node.instances:
            hb = i.get("last_heartbeat_at")
            if i.get("instance_id") and isinstance(hb, (int, float)):
                self.registry.note_heartbeat(str(i.get("agent_id") or ""), str(i["instance_id"]), float(hb), node.name)
        self.bus.publish("machine.update", self.machine_view(node))
        return self.pending.pop(node_id, [])

    def job_event(self, node_id: str, job_id: str, phase: str, detail: str = "") -> Job:
        job = self.jobs.get(job_id)
        if job is None:  # the service restarted while the node kept working on it
            job = Job(job_id=job_id, agent_id="", machine_id=node_id, count=1, ports=[])
            self.jobs[job_id] = job
        if phase not in (*PHASES, "failed"):
            raise ValueError(f"unknown phase {phase!r}")
        now = time.time()
        if not job.phases or job.phases[-1]["phase"] != phase:
            job.phases.append({"phase": phase, "at": iso(now)})
        job.state, job.detail = phase, detail or job.detail
        self.bus.publish("launch.phase", {"job_id": job.job_id, "agent_id": job.agent_id, "machine_id": job.machine_id,
                                          "phase": phase, "detail": detail})
        return job

    # ---- operator actions -----------------------------------------------------------------------
    def launch(self, agent_id: str, machine_id: str, count: int = 1) -> Job:
        node = self.nodes.get(machine_id)
        if node is None or not self.is_connected(node):
            raise LookupError(f"machine {machine_id!r} is not connected")
        if not 1 <= count <= 8:
            raise ValueError("count must be 1..8")
        ports = self._free_ports(node, count)
        job = Job(job_id="job-" + uuid.uuid4().hex[:10], agent_id=agent_id, machine_id=machine_id,
                  count=count, ports=ports)
        self.jobs[job.job_id] = job
        self.pending.setdefault(machine_id, []).append(
            {"id": job.job_id, "kind": "launch", "agent_id": agent_id, "port": ports[0], "ports": ports, "count": count})
        self.job_event(machine_id, job.job_id, "queued", "等待节点代理领取")
        return job

    def stop(self, agent_id: str, machine_id: str, instance_id: str = "", port: int | None = None) -> str:
        node = self.nodes.get(machine_id)
        if node is None:
            raise LookupError(f"machine {machine_id!r} unknown")
        cmd_id = "stop-" + uuid.uuid4().hex[:10]
        self.pending.setdefault(machine_id, []).append(
            {"id": cmd_id, "kind": "stop", "agent_id": agent_id, "port": port, "count": 0, "instance_id": instance_id})
        return cmd_id

    def _free_ports(self, node: Node, count: int) -> list[int]:
        used = {int(i["port"]) for i in node.instances if isinstance(i.get("port"), int)}
        for cmd in self.pending.get(node.node_id, []):
            used.update(cmd.get("ports") or [])
        for job in self.jobs.values():  # launched but not yet reported back by the node
            if job.machine_id == node.node_id and job.state not in ("online", "failed"):
                used.update(job.ports)
        ports, p = [], PORT_BASE
        while len(ports) < count:
            if p not in used:
                ports.append(p)
            p += 1
        return ports

    # ---- views ----------------------------------------------------------------------------------
    def is_connected(self, node: Node) -> bool:
        return time.time() - node.last_seen < self.timeout

    def sweep(self) -> None:
        """Announce nodes that stopped reporting."""
        for node in self.nodes.values():
            if node.connected and not self.is_connected(node):
                node.connected = False
                self.bus.publish("machine.update", self.machine_view(node))

    def machine_view(self, node: Node) -> dict[str, Any]:
        reg = self.registry
        insts: list[dict[str, Any]] = []
        known: set[str] = set()
        for r in node.instances:
            iid = str(r.get("instance_id") or "")
            agent = str(r.get("agent_id") or "")
            state = str(r.get("state") or "")
            seen = reg.instances.get(iid) if iid else None
            if state == "online":
                state = "heartbeat" if seen is None else ("online" if seen.online else "offline")
            elif state not in INSTANCE_STATES:
                state = "offline"
            if iid:
                known.add(iid)
            p = reg.profile(agent)
            insts.append({"agent_id": agent, "instance_id": iid, "display_name": p.display_name, "avatar": p.avatar,
                          "state": state, "port": r.get("port")})
        for inst in reg.instances.values():
            if inst.online and inst.machine == node.name and inst.instance_id not in known:
                p = reg.profile(inst.agent_id)
                insts.append({"agent_id": inst.agent_id, "instance_id": inst.instance_id, "display_name": p.display_name,
                              "avatar": p.avatar, "state": "online", "port": None})
        return {"id": node.node_id, "name": node.name, "address": node.address, "region": node.region,
                "cpu": node.cpu, "mem": node.mem, "latency_ms": node.latency_ms, "connected": self.is_connected(node),
                "last_seen_s": round(time.time() - node.last_seen, 1), "instances": insts}

    def machines(self) -> list[dict[str, Any]]:
        out = [self.machine_view(n) for n in sorted(self.nodes.values(), key=lambda n: n.name)]
        names = {n.name for n in self.nodes.values()}
        # Instances registered from machines without a node agent (manual start, /connect).
        regions: dict[str, list[dict[str, Any]]] = {}
        for inst in self.registry.instances.values():
            if inst.online and inst.machine not in names:
                p = self.registry.profile(inst.agent_id)
                regions.setdefault(inst.machine or "unknown", []).append(
                    {"agent_id": inst.agent_id, "instance_id": inst.instance_id, "display_name": p.display_name,
                     "avatar": p.avatar, "state": "online", "port": None})
        for name in sorted(regions):
            out.append({"id": name, "name": name, "address": "", "region": "", "cpu": None, "mem": None,
                        "latency_ms": None, "connected": False, "last_seen_s": None, "instances": regions[name]})
        return out
