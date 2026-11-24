"""Mirror of RDC: which experts exist, which instances are online, where they run.

RDC is the source of truth. It lists only instances whose last heartbeat is
recent (~15 s), carries no address and no heartbeat time, so:
- online/offline is derived by diffing consecutive polls;
- the machine of an instance is its RDC `region` (experts set it to the node name);
- exact heartbeat times come from node agents (host stdout) and from /connect's
  own registrar; for other instances `last_heartbeat_s` is "last seen in RDC".

Every card is checked against the capability catalog when it is synced (§9.2);
the result rides on the profile (`review`) and on GET /experts.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .catalog import CapabilityCatalog, Profile, order_key, parse_card, review
from .config import iso
from .events import EventBus

LOG = logging.getLogger("expertbus.registry")
OFFLINE_KEEP_S = 3600.0


class RdcClient:
    def __init__(self, base: str, token: str, tenant: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base = base.rstrip("/")
        self.http = httpx.AsyncClient(timeout=5.0, trust_env=False, transport=transport,
                                      headers={"Authorization": "Bearer " + token, "X-Tenant-ID": tenant})

    async def agents(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token = None
        for _ in range(50):
            params: dict[str, Any] = {"limit": 100}
            if token:
                params["continuationToken"] = token
            r = await self.http.get(self.base + "/v2/agents", params=params)
            r.raise_for_status()
            body = r.json()
            out.extend(a for a in body.get("agents", []) if isinstance(a, dict) and a.get("agentId"))
            token = body.get("continuationToken")
            if not token:
                break
        return out

    async def instances(self, agent_id: str) -> list[dict[str, Any]]:
        r = await self.http.get(f"{self.base}/v2/agents/{agent_id}/instances")
        if r.status_code == 404:
            return []
        r.raise_for_status()
        return [i for i in r.json().get("instances", []) if isinstance(i, dict) and i.get("instanceId")]

    async def close(self) -> None:
        await self.http.aclose()


@dataclass
class Instance:
    instance_id: str
    agent_id: str
    machine: str
    online: bool
    first_seen: float
    last_seen: float
    offline_since: float | None = None
    last_heartbeat: float | None = None  # exact, when a node agent or /connect reported it
    busy: bool = False
    current: dict[str, Any] | None = None
    max_concurrency: int = 1

    def heartbeat_age(self, now: float) -> float:
        ref = self.last_heartbeat if self.last_heartbeat is not None else self.last_seen
        return round(max(0.0, now - ref), 1)


class Registry:
    def __init__(self, rdc: RdcClient, bus: EventBus, state_dir: Path | None = None,
                 catalog: CapabilityCatalog | None = None) -> None:
        self.rdc = rdc
        self.bus = bus
        self.catalog = catalog or CapabilityCatalog()
        self.state_file = state_dir / "seen.json" if state_dir else None
        self.agents: dict[str, Profile] = {}
        self.instances: dict[str, Instance] = {}
        self.seen: dict[str, dict[str, str]] = {}  # agent_id -> {instance_id: machine} ever registered
        self.status = "starting"
        self.last_poll = 0.0
        self.beats: deque[float] = deque(maxlen=5000)
        self.hb: dict[str, float] = {}  # instance_id -> exact last heartbeat (may precede the first poll)
        self.polled = asyncio.Event()
        self._load_seen()

    # ---- persistence of "ever seen" counts -------------------------------------------------
    def _load_seen(self) -> None:
        if self.state_file and self.state_file.exists():
            try:
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                # older files hold a plain list of instance ids (machine unknown)
                self.seen = {k: (dict.fromkeys(v, "") if isinstance(v, list) else {str(i): str(m) for i, m in v.items()})
                             for k, v in raw.items() if isinstance(v, (list, dict))}
            except (OSError, ValueError):
                LOG.warning("ignoring unreadable %s", self.state_file)

    def _save_seen(self) -> None:
        if not self.state_file:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: dict(sorted(v.items())) for k, v in self.seen.items()}), encoding="utf-8")
        tmp.replace(self.state_file)

    # ---- polling ------------------------------------------------------------------------------
    async def poll_once(self) -> None:
        try:
            listed = await self.rdc.agents()
            ids = [a["agentId"] for a in listed]
            results = await asyncio.gather(*(self.rdc.instances(a) for a in ids))
        except (httpx.HTTPError, ValueError) as exc:
            if self.status != "unreachable":
                LOG.warning("RDC poll failed: %s", exc)
            self.status = "unreachable"  # keep the last picture; do not flap everything offline
            return
        now = time.time()
        self.status = "running"
        self.last_poll = now
        agents: dict[str, Profile] = {}
        for a in listed:
            card = a.get("card") if isinstance(a.get("card"), dict) else {}
            prof = parse_card(a["agentId"], card.get("rawJson"))
            prof.review = review(prof, self.catalog)
            agents[a["agentId"]] = prof
        self.agents = agents
        present: dict[str, tuple[str, dict[str, Any]]] = {}
        for agent_id, items in zip(ids, results, strict=True):
            for item in items:
                if str(item.get("health", "ONLINE")).upper() in ("ONLINE", "HEALTHY", "UP"):
                    present[item["instanceId"]] = (agent_id, item)
        dirty = False
        for iid, (agent_id, item) in present.items():
            inst = self.instances.get(iid)
            machine = str(item.get("region") or "")
            if inst is None:
                inst = Instance(iid, agent_id, machine, False, now, now, last_heartbeat=self.hb.get(iid))
                self.instances[iid] = inst
            inst.last_seen = now
            inst.machine = machine or inst.machine
            inst.max_concurrency = int(item.get("maxConcurrency") or 1)
            seen = self.seen.setdefault(agent_id, {})
            if iid not in seen:
                # A new instance on a machine supersedes that expert's instances which already left the
                # machine (a relaunch); offline instances elsewhere still count toward "total".
                for old, where in list(seen.items()):
                    if old not in present and where in (machine, ""):
                        del seen[old]
                        gone = self.instances.get(old)
                        if gone is not None and not gone.online:
                            del self.instances[old]
                seen[iid] = machine
                dirty = True
            if not inst.online:
                inst.online, inst.offline_since = True, None
                self._publish_instance("instance.online", inst)
        for inst in list(self.instances.values()):
            if inst.online and inst.instance_id not in present:
                inst.online, inst.offline_since, inst.busy, inst.current = False, now, False, None
                self._publish_instance("instance.offline", inst)
            elif not inst.online and inst.offline_since and now - inst.offline_since > OFFLINE_KEEP_S:
                del self.instances[inst.instance_id]
                self.hb.pop(inst.instance_id, None)
        if dirty:
            self._save_seen()
        self.polled.set()

    async def run(self, interval: float) -> None:
        while True:
            await self.poll_once()
            await asyncio.sleep(interval)

    def _publish_instance(self, kind: str, inst: Instance) -> None:
        p = self.profile(inst.agent_id)
        online, total, _ = self.counts(inst.agent_id)
        self.bus.publish(kind, {"agent_id": inst.agent_id, "instance_id": inst.instance_id, "machine": inst.machine,
                                "display_name": p.display_name, "avatar": p.avatar, "online": online, "total": total})

    # ---- inputs from node agents, /connect and member plugins ---------------------------------
    def note_heartbeat(self, agent_id: str, instance_id: str, at: float, machine: str = "") -> None:
        if at <= self.hb.get(instance_id, 0.0):
            return
        self.hb[instance_id] = at
        inst = self.instances.get(instance_id)
        if inst is not None:
            inst.last_heartbeat = at
        self.beats.append(at)
        self.bus.publish("instance.heartbeat", {"agent_id": agent_id, "instance_id": instance_id,
                                                "machine": machine or (inst.machine if inst else ""),
                                                "heartbeat_at": iso(at)})

    def set_activity(self, instance_id: str, busy: bool, session_id: str = "", task_title: str = "") -> bool:
        inst = self.instances.get(instance_id)
        if inst is None:
            return False
        inst.busy = busy
        inst.current = {"session_id": session_id, "task_title": task_title} if busy else None
        return True

    # ---- views ------------------------------------------------------------------------------
    def profile(self, agent_id: str) -> Profile:
        return self.agents.get(agent_id) or parse_card(agent_id, None)

    def online_instances(self, agent_id: str) -> list[Instance]:
        return [i for i in self.instances.values() if i.agent_id == agent_id and i.online]

    def counts(self, agent_id: str) -> tuple[int, int, float]:
        """(online, total ever seen, busy share of online instances)."""
        live = self.online_instances(agent_id)
        total = len(self.seen.get(agent_id, ()))
        if agent_id in self.agents:
            total = max(total, 1)  # RDC knows the agent, so at least one instance once registered
        load = round(sum(1 for i in live if i.busy) / len(live), 2) if live else 0.0
        return len(live), max(total, len(live)), load

    def instance_view(self, inst: Instance, now: float) -> dict[str, Any]:
        return {"instance_id": inst.instance_id, "machine": inst.machine, "online": inst.online,
                "last_heartbeat_s": inst.heartbeat_age(now), "busy": inst.busy, "current": inst.current}

    def expert(self, agent_id: str) -> dict[str, Any] | None:
        if agent_id not in self.agents:
            return None
        now = time.time()
        online, total, load = self.counts(agent_id)
        insts = sorted((i for i in self.instances.values() if i.agent_id == agent_id),
                       key=lambda i: (not i.online, i.machine, i.first_seen))
        return {**self.agents[agent_id].public(), "online": online, "total": total, "load": load,
                "instances": [self.instance_view(i, now) for i in insts]}

    def experts(self) -> list[dict[str, Any]]:
        return [e for a in sorted(self.agents, key=order_key) if (e := self.expert(a))]

    def candidates(self, station: str) -> list[Profile]:
        return sorted((p for p in self.agents.values() if station in p.stations), key=lambda p: order_key(p.agent_id))

    def declaring(self, capability: str) -> list[Profile]:
        """Every expert version whose card declares this capability (§9.4 candidates), by agent_id."""
        return sorted((p for p in self.agents.values() if capability in p.capabilities), key=lambda p: p.agent_id)

    def presence(self) -> list[dict[str, Any]]:
        out = []
        for agent_id in sorted(self.agents, key=order_key):
            live = self.online_instances(agent_id)
            out.append({"member_name": agent_id, "online": bool(live), "instances": len(live),
                        "machine": live[0].machine if live else ""})
        return out

    def heartbeat_series(self, now: float, window: int = 120) -> list[dict[str, Any]]:
        start = int(now) - window + 1
        buckets = [0] * window
        for t in self.beats:
            k = int(t) - start
            if 0 <= k < window:
                buckets[k] += 1
        return [{"t": iso(start + k), "count": c} for k, c in enumerate(buckets)]
