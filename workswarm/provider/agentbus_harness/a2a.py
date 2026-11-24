"""The Agent Bus as seen by a caller: token, Gateway streaming call, instance presence.

* Keycloak ``client_credentials`` token, cached until shortly before it expires.
* Gateway ``POST /a2a/agents/{agent_id}`` JSON-RPC ``SendStreamingMessage``;
  the Gateway picks the instance. Errors arrive either as a plain JSON-RPC
  body (``error.data.code`` / ``retryable``) or as an error frame in the stream.
* Which instances are online: the expert-bus service ``/api/resolve``, else
  RDC's instance list. Only used to decide when a retry can go elsewhere.

Every loopback call bypasses proxies (``trust_env=False`` on the client).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from collections.abc import AsyncIterator

import httpx

logger = logging.getLogger(__name__)

CALLER_KEYS = ("gateway_url", "token_url", "client_id", "client_secret", "subject")
# Gateway codes after which another instance (or the same Gateway a moment
# later) may succeed. Authorization and validation failures never qualify.
RETRYABLE_CODES = frozenset(
    {
        "ROUTE_NO_CANDIDATES",
        "ROUTE_RESOLVE_FAILED",
        "FORWARD_FAILED",
        "BAD_GATEWAY",
        "SERVICE_UNAVAILABLE",
        "RDC_UNAVAILABLE",
        "DISCOVERY_UNAVAILABLE",
        "STREAM_INTERRUPTED",
        "STREAM_NOT_AVAILABLE",
        "RECEIVER_UNAVAILABLE",
    }
)


@dataclass(frozen=True)
class Caller:
    """The bus client identity from ``caller.json``."""

    gateway_url: str
    token_url: str
    client_id: str
    client_secret: str = field(repr=False)
    subject: str
    rdc_url: str = ""
    registry_token: str = field(default="", repr=False)
    tenant: str = ""

    @classmethod
    def load(cls, path: str) -> Caller:
        raw = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        missing = [key for key in CALLER_KEYS if not raw.get(key)]
        if missing:
            raise ValueError(f"{path} lacks {', '.join(missing)}")
        return cls(
            gateway_url=str(raw["gateway_url"]).rstrip("/"),
            token_url=str(raw["token_url"]),
            client_id=str(raw["client_id"]),
            client_secret=str(raw["client_secret"]),
            subject=str(raw["subject"]),
            rdc_url=str(raw.get("rdc_url") or "").rstrip("/"),
            registry_token=str(raw.get("registry_token") or ""),
            tenant=str(raw.get("tenant") or ""),
        )


class GatewayError(Exception):
    """A failed expert call, classified for the failover decision."""

    def __init__(self, message: str, *, code: str, retryable: bool, category: str = "server_unavailable") -> None:
        super().__init__(message)
        self.message = message[:500]
        self.code = code
        self.retryable = retryable
        self.category = category


def rpc_error(error: Any, *, http_status: int | None = None) -> GatewayError:
    """Classify a JSON-RPC ``error`` object from the Gateway."""
    error = error if isinstance(error, dict) else {"message": str(error)}
    data = error.get("data") if isinstance(error.get("data"), dict) else {}
    code = str(data.get("code") or error.get("code") or (f"HTTP_{http_status}" if http_status else "RPC_ERROR"))
    retryable = data.get("retryable") is True or code in RETRYABLE_CODES
    category = (
        "auth_required"
        if code.startswith("AUTH") or code == "CALLER_NOT_AUTHORIZED"
        else ("server_unavailable" if retryable else "provider_error")
    )
    return GatewayError(str(error.get("message") or code), code=code, retryable=retryable, category=category)


def http_error(status: int, body: bytes) -> GatewayError:
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        return rpc_error(payload["error"], http_status=status)
    retryable = status in (502, 503, 504)
    return GatewayError(
        f"Gateway HTTP {status}",
        code=f"HTTP_{status}",
        retryable=retryable,
        category="auth_required" if status in (401, 403) else "server_unavailable",
    )


class TokenCache:
    """One client-credentials token, refreshed 30 s before it expires.

    Calls made with it are the bus client's own (``subject`` = its service
    account): fine for experts every member may use, refused by experts that
    serve each user their own data (contracts §8).
    """

    def __init__(self, caller: Caller) -> None:
        self._caller = caller
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

    @property
    def subject(self) -> str:
        return self._caller.subject

    def invalidate(self) -> None:
        self._token, self._expires = "", 0.0

    async def get(self, http: httpx.AsyncClient) -> str:
        async with self._lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
            caller = self._caller
            try:
                response = await http.post(
                    caller.token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": caller.client_id,
                        "client_secret": caller.client_secret,
                    },
                    timeout=10,
                )
            except httpx.HTTPError as exc:
                raise GatewayError(
                    f"token endpoint unreachable: {type(exc).__name__}", code="TOKEN_UNREACHABLE", retryable=True
                ) from exc
            if response.status_code >= 400:
                raise GatewayError(
                    f"token endpoint HTTP {response.status_code}",
                    code=f"TOKEN_HTTP_{response.status_code}",
                    retryable=response.status_code >= 500,
                    category="auth_required",
                )
            payload = response.json()
            self._token = str(payload["access_token"])
            self._expires = time.monotonic() + max(0.0, float(payload.get("expires_in") or 60) - 30)
            return self._token


def _claims(token: str) -> dict[str, Any]:
    """JWT payload, unchecked: only used to name the token's own subject (the Gateway verifies it)."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


_USER_LOGINS: dict[str, UserTokenCache] = {}


class UserTokenCache:
    """The login of the person using this WorkSwarm, so experts see who the call is for.

    ``path`` is the file ``busctl.py login <user>`` writes (``token_url``,
    ``client_id``, ``refresh_token``): one person, one WorkSwarm. Access tokens
    are refreshed 30 s before they expire; a rotated refresh token is written
    back so a restart keeps the login. A refused refresh means the login is
    over: the call fails (``LOGIN_EXPIRED``) instead of falling back to the
    service account.
    """

    def __init__(self, path: str) -> None:
        self._path = Path(path).expanduser()
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        missing = [k for k in ("token_url", "client_id", "refresh_token") if not raw.get(k)]
        if missing:
            raise ValueError(f"{path} lacks {', '.join(missing)}")
        self._raw = raw
        self._token = ""
        self._expires = 0.0
        self.subject = str(raw.get("user_id") or "")
        self.username = str(raw.get("username") or "")
        self._lock = asyncio.Lock()

    @classmethod
    def shared(cls, path: str) -> UserTokenCache:
        """One cache per login file in this process: every member refreshes the same login."""
        key = str(Path(path).expanduser().resolve())
        if key not in _USER_LOGINS:
            _USER_LOGINS[key] = cls(key)
        return _USER_LOGINS[key]

    def invalidate(self) -> None:
        self._token, self._expires = "", 0.0

    async def get(self, http: httpx.AsyncClient) -> str:
        async with self._lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
            try:
                response = await http.post(self._raw["token_url"], timeout=10, data={
                    "grant_type": "refresh_token", "client_id": self._raw["client_id"],
                    "refresh_token": self._raw["refresh_token"]})
            except httpx.HTTPError as exc:
                raise GatewayError(
                    f"token endpoint unreachable: {type(exc).__name__}", code="TOKEN_UNREACHABLE", retryable=True
                ) from exc
            if response.status_code >= 500:
                raise GatewayError(f"token endpoint HTTP {response.status_code}",
                                   code=f"TOKEN_HTTP_{response.status_code}", retryable=True)
            if response.status_code >= 400:
                raise GatewayError(
                    f"Agent Bus login of {self.username or 'this user'} has ended; log in again (busctl.py login)",
                    code="LOGIN_EXPIRED", retryable=False, category="auth_required")
            payload = response.json()
            token = str(payload["access_token"])
            self.subject = str(_claims(token).get("sub") or self.subject)
            rotated = payload.get("refresh_token")
            if rotated and rotated != self._raw["refresh_token"]:
                self._raw = {**self._raw, "refresh_token": rotated}
                self._save()
            self._token = token
            self._expires = time.monotonic() + max(0.0, float(payload.get("expires_in") or 60) - 30)
            return self._token

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._raw, indent=2), encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, self._path)


def request_body(brief: str, metadata: dict[str, Any], context_id: str = "") -> dict[str, Any]:
    """A2A 1.0 ``SendStreamingMessage``; ``context_id`` becomes ``message.contextId`` (omitted when empty)."""
    message: dict[str, Any] = {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": brief}]}
    if context_id:
        message["contextId"] = context_id
    if metadata:
        message["metadata"] = metadata
    return {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "SendStreamingMessage", "params": {"message": message}}


async def open_stream(
    http: httpx.AsyncClient,
    caller: Caller,
    tokens: TokenCache | UserTokenCache,
    agent_id: str,
    body: dict[str, Any],
    *,
    timeout: httpx.Timeout,
) -> httpx.Response:
    """POST the call and return the open SSE response, or raise ``GatewayError``.

    A 401 refreshes the token once (it may have been revoked early).
    """
    url = f"{caller.gateway_url}/a2a/agents/{agent_id}"
    for refresh in (False, True):
        headers = {
            "Authorization": "Bearer " + await tokens.get(http),
            "X-User-ID": tokens.subject,
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
        }
        request = http.build_request("POST", url, json=body, headers=headers, timeout=timeout)
        response = await http.send(request, stream=True)
        if response.status_code == 401 and not refresh:
            await response.aclose()
            tokens.invalidate()
            continue
        if response.status_code >= 400 or "text/event-stream" not in response.headers.get("content-type", ""):
            # Admission and routing failures come back as one JSON-RPC body, not a stream.
            raw = await response.aread()
            await response.aclose()
            raise http_error(response.status_code, raw) if response.status_code >= 400 else _plain_error(raw)
        return response
    raise AssertionError("unreachable")


async def get_task(
    http: httpx.AsyncClient, caller: Caller, tokens: TokenCache, agent_id: str, task_id: str
) -> dict[str, Any]:
    """JSON-RPC ``GetTask`` through the Gateway, which routes it to the instance that owns the task.

    Returns the task (``{id, status, artifacts, ...}``) or raises ``GatewayError``; the expert host keeps
    a task it was running when the caller went away, so a broken stream can still be read to its end."""
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "GetTask", "params": {"id": task_id}}
    url = f"{caller.gateway_url}/a2a/agents/{agent_id}"
    for refresh in (False, True):
        headers = {"Authorization": "Bearer " + await tokens.get(http), "X-User-ID": caller.subject,
                   "Content-Type": "application/json"}
        try:
            response = await http.post(url, json=body, headers=headers, timeout=15)
        except httpx.HTTPError as exc:
            raise GatewayError(f"Gateway unreachable: {type(exc).__name__}", code=type(exc).__name__,
                               retryable=True) from exc
        if response.status_code == 401 and not refresh:
            tokens.invalidate()
            continue
        if response.status_code >= 400:
            raise http_error(response.status_code, response.content)
        try:
            payload = response.json()
        except ValueError as exc:
            raise GatewayError("GetTask answered without JSON", code="NOT_JSON", retryable=True) from exc
        if isinstance(payload, dict) and "error" in payload:
            raise rpc_error(payload["error"], http_status=response.status_code)
        task = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(task, dict) and isinstance(task.get("task"), dict):
            task = task["task"]
        if not isinstance(task, dict):
            raise GatewayError("GetTask returned no task", code="NO_TASK", retryable=True)
        return task
    raise AssertionError("unreachable")


def _plain_error(raw: bytes) -> GatewayError:
    try:
        payload = json.loads(raw)
    except ValueError:
        return GatewayError("Gateway answered without a stream", code="NOT_A_STREAM", retryable=True)
    if isinstance(payload, dict) and "error" in payload:
        return rpc_error(payload["error"])
    return GatewayError("Gateway answered without a stream", code="NOT_A_STREAM", retryable=True)


async def sse_frames(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Yield each SSE ``data`` payload as JSON (non-JSON payloads are skipped)."""
    data: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data:
                try:
                    frame = json.loads("\n".join(data))
                except ValueError:
                    frame = None
                if isinstance(frame, dict):
                    yield frame
            data = []
            continue
        if line.startswith(":"):
            continue
        key, _, value = line.partition(":")
        if key == "data":
            data.append(value[1:] if value.startswith(" ") else value)
    if data:
        try:
            frame = json.loads("\n".join(data))
        except ValueError:
            return
        if isinstance(frame, dict):
            yield frame


async def online_instances(http: httpx.AsyncClient, caller: Caller, service_url: str, agent_id: str) -> set[str] | None:
    """Instance ids currently online for ``agent_id``; ``None`` when nobody can tell."""
    if service_url:
        try:
            response = await http.get(f"{service_url}/api/resolve/{agent_id}", timeout=2)
            if response.status_code == 200:
                payload = response.json()
                return {
                    str(i.get("instance_id") or i.get("instanceId"))
                    for i in payload.get("instances", [])
                    if isinstance(i, dict)
                    and i.get("online") is not False
                    and str(i.get("state") or "online").lower() == "online"
                }
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
    if caller.rdc_url and caller.registry_token:
        try:
            response = await http.get(
                f"{caller.rdc_url}/v2/agents/{agent_id}/instances",
                timeout=2,
                headers={"Authorization": "Bearer " + caller.registry_token, "X-Tenant-ID": caller.tenant},
            )
            if response.status_code == 200:
                return {
                    str(i.get("instanceId"))
                    for i in response.json().get("instances", [])
                    if isinstance(i, dict) and str(i.get("health") or "ONLINE").upper() == "ONLINE"
                }
            if response.status_code == 404:
                return set()
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
    return None
