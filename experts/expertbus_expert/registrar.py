"""Keep one expert instance registered in RDC: register, heartbeat, re-register, deregister.

RDC hides an instance whose last heartbeat is older than ~15 s, so the default
interval is 8 s. A 404 on heartbeat means RDC forgot the instance (restart or
expiry); register again with the same body.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

LOG = logging.getLogger("expertbus.registrar")


@dataclass
class Registration:
    rdc_url: str
    registry_token: str
    tenant: str
    agent_id: str
    address: str
    port: int
    endpoint_path: str
    card: dict[str, Any]
    max_concurrency: int = 1
    region: str = ""
    interval: float = 8.0
    instance_id: str | None = None
    on_state: Callable[[str, dict[str, Any]], None] | None = field(default=None, repr=False)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.registry_token, "X-Tenant-ID": self.tenant}

    def _body(self) -> dict[str, Any]:
        return {"address": self.address, "port": self.port, "endpointPath": self.endpoint_path,
                "serviceId": self.agent_id, "maxConcurrency": self.max_concurrency, "region": self.region,
                "frameworkType": "JIUWEN", "contractVersion": "1.0.0", "capabilityVersion": "1.0.0",
                "agentCardJson": json.dumps(self.card, ensure_ascii=False)}

    def _emit(self, state: str, **info: Any) -> None:
        if self.on_state:
            self.on_state(state, info)

    async def register(self, client: httpx.AsyncClient) -> None:
        r = await client.post(f"{self.rdc_url}/v2/agents/{self.agent_id}/instances",
                              headers=self._headers(), json=self._body())
        r.raise_for_status()
        self.instance_id = r.json()["instanceId"]
        self._emit("registered", instance_id=self.instance_id)

    async def heartbeat(self, client: httpx.AsyncClient) -> None:
        r = await client.put(f"{self.rdc_url}/v2/agents/{self.agent_id}/instances/{self.instance_id}/heartbeat",
                             headers=self._headers())
        if r.status_code == 404:
            LOG.warning("instance %s unknown to RDC, registering again", self.instance_id)
            await self.register(client)
            return
        r.raise_for_status()
        self._emit("heartbeat", instance_id=self.instance_id)

    async def deregister(self, client: httpx.AsyncClient) -> None:
        if not self.instance_id:
            return
        r = await client.delete(f"{self.rdc_url}/v2/agents/{self.agent_id}/instances/{self.instance_id}",
                                headers=self._headers())
        if r.status_code not in (200, 204, 404):
            r.raise_for_status()
        self._emit("deregistered", instance_id=self.instance_id)

    async def run(self, stop: asyncio.Event) -> None:
        backoff = 1.0
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            try:
                while not stop.is_set():
                    try:
                        if self.instance_id is None:
                            await self.register(client)
                        else:
                            await self.heartbeat(client)
                        backoff = 1.0
                        wait = self.interval
                    except httpx.HTTPError as exc:
                        LOG.warning("registry call failed: %s", exc)
                        self._emit("registry_error", error=type(exc).__name__)
                        wait = min(backoff, self.interval)
                        backoff = min(backoff * 2, 30.0)
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass
            finally:
                try:
                    await self.deregister(client)
                except httpx.HTTPError as exc:
                    LOG.warning("deregister failed: %s", exc)
