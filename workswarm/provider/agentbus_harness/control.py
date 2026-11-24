"""The expert-bus service's ruling on each board task (contracts §4.2).

Before a member calls its expert it asks ``claim``: run (with the brief built
from formal results), reuse (the formal result already exists), query (an
earlier call has a remote task to read), wait (upstream, pause, review,
offline) or reject (not on the confirmed graph, branch not taken, stopped).
The member reports the remote task id as soon as it has one, commits the
answer, and reports a call that ended without one (``lost``).

Without the service nothing runs: an unreachable authority is a failure, not
a reason to fall back to the board.
"""

from __future__ import annotations

from typing import Any

import httpx


class ControlError(Exception):
    """The service could not be asked or refused the request."""


def context_id(decision: dict[str, Any]) -> str:
    """The A2A ``contextId`` of a call the service ruled on: ``eb-<plan_id>-<node_id>-<attempt>`` (contracts §9.7).

    The Gateway records it as the call's ``conversation_id`` in RDC's authorization audit, which ties
    every audit record of the call to its graph node. Empty when the ruling lacks any of the three."""
    plan, node, attempt = decision.get("plan_id"), decision.get("node_id"), decision.get("attempt")
    if not plan or not node or attempt in (None, ""):
        return ""
    return f"eb-{plan}-{node}-{attempt}"


class Control:
    def __init__(self, http: httpx.AsyncClient, service_url: str) -> None:
        self._http = http
        self._url = service_url.rstrip("/")

    async def _post(self, path: str, body: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        try:
            response = await self._http.post(f"{self._url}/api{path}", json=body, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ControlError(f"expert-bus service unreachable: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text[:200]
            raise ControlError(f"expert-bus service HTTP {response.status_code}: {detail}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ControlError("expert-bus service answered without an object")
        return payload

    async def claim(self, task_id: str, member: str, wait_s: float = 20.0) -> dict[str, Any]:
        return await self._post("/claims", {"task_id": task_id, "member": member, "wait_s": wait_s},
                                timeout=wait_s + 10)

    async def remote(self, call_id: str, remote_task_id: str, instance: str | None, machine: str | None) -> None:
        await self._post(f"/calls/{call_id}/remote",
                         {"remote_task_id": remote_task_id, "instance": instance or "", "machine": machine or ""})

    async def querying(self, call_id: str) -> None:
        await self._post(f"/calls/{call_id}/querying", {})

    async def lost(self, call_id: str, reason: str) -> dict[str, Any]:
        return await self._post(f"/calls/{call_id}/lost", {"reason": reason})

    async def commit(self, call_id: str, *, text: str, result: dict[str, Any] | None, instance: str | None,
                     machine: str | None, model: str | None, elapsed_s: float) -> dict[str, Any]:
        return await self._post(f"/calls/{call_id}/commit", {
            "text": text, "result": result, "instance": instance or "", "machine": machine or "",
            "model": model or "", "elapsed_s": round(elapsed_s, 1)})
