"""POST /connect: register an already-running A2A expert on its behalf and keep it alive.

The card is fetched from the given URL (untrusted input), registered in RDC with
the address of its first JSONRPC interface, and heartbeated by the experts'
own Registration until the card URL stops answering twice in a row.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .registry import Registry

LOG = logging.getLogger("expertbus.connect")
AGENT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
CARD_PATH = "/.well-known/agent-card.json"


def _registration_cls(experts_dir: Path):  # type: ignore[no-untyped-def]
    if str(experts_dir) not in sys.path:
        sys.path.insert(0, str(experts_dir))
    from expertbus_expert.registrar import Registration  # noqa: PLC0415 - lives in the experts tree
    return Registration


@dataclass
class Connection:
    agent_id: str
    instance_id: str
    card_url: str
    machine: str
    stop: asyncio.Event
    task: asyncio.Task | None = None


class Connector:
    def __init__(self, bus_cfg: dict[str, Any], registry: Registry, experts_dir: Path,
                 transport: httpx.AsyncBaseTransport | None = None, interval: float = 8.0) -> None:
        self.cfg = bus_cfg
        self.registry = registry
        self.experts_dir = experts_dir
        self.transport = transport
        self.interval = interval
        self.connections: dict[str, Connection] = {}

    def card_url(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("url must be an http(s) address of an agent card")
        return url if parts.path not in ("", "/") else url.rstrip("/") + CARD_PATH

    async def connect(self, url: str, machine: str = "") -> dict[str, str]:
        card_url = self.card_url(url)
        async with httpx.AsyncClient(trust_env=False, transport=self.transport, timeout=5.0) as http:
            r = await http.get(card_url)
            r.raise_for_status()
            card = r.json()
        if not isinstance(card, dict):
            raise ValueError("agent card is not a JSON object")
        agent_id = card.get("name")
        if not isinstance(agent_id, str) or not AGENT_ID.match(agent_id):
            raise ValueError("agent card name must be a lowercase agent id")
        iface = next((i for i in card.get("supportedInterfaces") or [] if isinstance(i, dict) and i.get("url")), None)
        endpoint = (iface or {}).get("url") or card.get("url")
        ep = urlsplit(endpoint or "")
        if not ep.hostname or not ep.port:
            raise ValueError("agent card has no interface url with host and port")
        for c in self.connections.values():
            if c.agent_id == agent_id and c.card_url == card_url and not c.stop.is_set():
                return {"agent_id": c.agent_id, "instance_id": c.instance_id}
        machine = machine or urlsplit(card_url).hostname or "external"
        stop = asyncio.Event()
        Registration = _registration_cls(self.experts_dir)

        def on_state(state: str, info: dict[str, Any]) -> None:
            if state == "heartbeat" and info.get("instance_id"):
                self.registry.note_heartbeat(agent_id, info["instance_id"], time.time(), machine)

        reg = Registration(rdc_url=self.cfg["rdc_url"], registry_token=self.cfg["registry_token"],
                           tenant=self.cfg["tenant"], agent_id=agent_id, address=ep.hostname, port=ep.port,
                           endpoint_path=ep.path or "/", card=card, region=machine, interval=self.interval,
                           on_state=on_state)
        async with httpx.AsyncClient(timeout=8.0, trust_env=False, transport=self.transport) as http:
            await reg.register(http)
        # pull RDC now, so /experts already lists the new card when the caller refreshes after this reply
        await self.registry.poll_once()
        conn = Connection(agent_id, reg.instance_id, card_url, machine, stop)
        self.connections[reg.instance_id] = conn
        conn.task = asyncio.ensure_future(self._keep(conn, reg))
        return {"agent_id": agent_id, "instance_id": reg.instance_id}

    async def _keep(self, conn: Connection, reg: Any) -> None:
        health = asyncio.ensure_future(self._health(conn))
        try:
            await reg.run(conn.stop)  # heartbeats until stop, then deregisters
        finally:
            conn.stop.set()
            health.cancel()
            self.connections.pop(conn.instance_id, None)
            LOG.info("connection %s/%s closed", conn.agent_id, conn.instance_id)

    async def _health(self, conn: Connection) -> None:
        failures = 0
        async with httpx.AsyncClient(trust_env=False, transport=self.transport, timeout=4.0) as http:
            while not conn.stop.is_set():
                await asyncio.sleep(self.interval)
                try:
                    ok = (await http.get(conn.card_url)).status_code == 200
                except httpx.HTTPError:
                    ok = False
                failures = 0 if ok else failures + 1
                if failures >= 2:
                    LOG.warning("%s stopped answering at %s; deregistering", conn.agent_id, conn.card_url)
                    conn.stop.set()

    async def close(self) -> None:
        for c in list(self.connections.values()):
            c.stop.set()
        await asyncio.gather(*(c.task for c in list(self.connections.values()) if c.task), return_exceptions=True)
