"""Call an expert through the Agent Gateway (A2A SendStreamingMessage) and collect its answer."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Callable

import httpx


@dataclass
class Answer:
    text: str = ""
    result: dict[str, Any] | None = None
    instance: str = ""
    machine: str = ""
    state: str = ""
    error: str = ""
    seconds: float = 0.0
    events: int = 0
    tools: list[str] = field(default_factory=list)


class GatewayClient:
    def __init__(self, caller: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.caller = caller
        self.http = httpx.AsyncClient(trust_env=False, transport=transport, timeout=httpx.Timeout(10, read=90))
        self._token = ""
        self._expires = 0.0

    async def token(self) -> str:
        if self._token and time.time() < self._expires - 30:
            return self._token
        c = self.caller
        r = await self.http.post(c["token_url"], data={"grant_type": "client_credentials", "client_id": c["client_id"],
                                                       "client_secret": c["client_secret"]})
        r.raise_for_status()
        body = r.json()
        self._token = body["access_token"]
        self._expires = time.time() + float(body.get("expires_in", 300))
        return self._token

    async def ask(self, agent_id: str, text: str, metadata: dict[str, Any] | None = None, timeout: float = 90.0,
                  on_start: Callable[[str, str], None] | None = None) -> Answer:
        """Stream one request; `on_start(instance, machine)` fires on the profile's start phase."""
        ans = Answer()
        started = time.monotonic()
        try:
            headers = {"Authorization": "Bearer " + await self.token(), "X-User-ID": self.caller["subject"],
                       "Accept": "text/event-stream", "Content-Type": "application/json"}
        except (httpx.HTTPError, KeyError) as exc:
            ans.error = f"取令牌失败：{type(exc).__name__}"
            return ans
        message: dict[str, Any] = {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": text}]}
        if metadata:
            message["metadata"] = metadata
        body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "SendStreamingMessage",
                "params": {"message": message}}
        url = f"{self.caller['gateway_url'].rstrip('/')}/a2a/agents/{agent_id}"
        deltas: list[str] = []
        try:
            async with self.http.stream("POST", url, json=body, headers=headers,
                                        timeout=httpx.Timeout(10, read=timeout)) as resp:
                if resp.status_code != 200:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    ans.error = f"HTTP {resp.status_code} {raw[:120]}"
                    return ans
                async for line in resp.aiter_lines():
                    if time.monotonic() - started > timeout:
                        ans.error = "超时"
                        break
                    if not line.startswith("data:"):
                        continue
                    try:
                        frame = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if "error" in frame:
                        ans.error = str(frame["error"].get("message") if isinstance(frame["error"], dict) else frame["error"])[:160]
                        break
                    self._absorb(frame.get("result") or {}, ans, deltas, on_start)
        except httpx.HTTPError as exc:
            ans.error = f"{type(exc).__name__}"
        if not ans.text:
            ans.text = "".join(deltas)
        ans.seconds = round(time.monotonic() - started, 2)
        return ans

    @staticmethod
    def _absorb(result: dict[str, Any], ans: Answer, deltas: list[str],
                on_start: Callable[[str, str], None] | None) -> None:
        update = result.get("statusUpdate") or {}
        status = update.get("status") or (result.get("task") or {}).get("status") or {}
        if status.get("state"):
            ans.state = status["state"]
        for part in (status.get("message") or {}).get("parts", []):
            data = part.get("data")
            if not isinstance(data, dict):
                continue
            ans.events += 1
            kind = data.get("type")
            if kind == "phase" and data.get("name") == "start":
                ans.instance = str(data.get("instance") or "")
                ans.machine = str(data.get("machine") or "")
                if on_start and ans.instance:
                    on_start(ans.instance, ans.machine)
            elif kind == "text":
                deltas.append(str(data.get("delta") or ""))
            elif kind == "tool_start":
                ans.tools.append(str(data.get("name") or ""))
        art = (result.get("artifactUpdate") or {}).get("artifact") or {}
        if art.get("name") == "answer":
            for part in art.get("parts", []):
                if isinstance(part.get("text"), str):
                    ans.text = part["text"]
                elif isinstance(part.get("data"), dict) and part["data"].get("type") == "result":
                    ans.result = part["data"]

    async def close(self) -> None:
        await self.http.aclose()
