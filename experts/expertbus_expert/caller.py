"""Who is this call for: verify the caller identity the Agent Gateway forwards (contracts §8).

The Gateway admits a call only with the user's own login token (its subject must
equal ``x-user-id``) and forwards three headers to the expert:

    x-user-id               the user the call is made for
    x-origin-authorization  "Bearer <that user's login token>"
    x-trusted-context       base64url JSON + ".none" -- unsigned in Agent Bus 0.1.3

None of them is taken as is: an expert port can be reached without the Gateway,
and the context carries no signature. ``CallerVerifier.verify`` asks RDC
(``POST /v2/authorization/invocations:check``) to check the token against the
identity provider and the user's admission to this expert, and returns the
user's roles. Anything short of an explicit "allowed" fails closed.
"""
from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

USER_HEADER = "x-user-id"
TOKEN_HEADER = "x-origin-authorization"


@dataclass(frozen=True)
class Caller:
    user_id: str
    username: str
    roles: tuple[str, ...]


class CallerRejected(Exception):
    """The call cannot be tied to an admitted user. ``code`` is stable, ``str()`` is for people."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def token_claims(bearer: str) -> dict[str, Any]:
    """Decode the payload of a JWT without checking it.

    Only call this on a token RDC has just verified: the identity provider
    checked the signature of exactly this string, so its claims are authentic.
    """
    token = bearer.removeprefix("Bearer ").strip()
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


class CallerVerifier:
    def __init__(self, rdc_url: str, tenant: str, agent_id: str, *,
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 5.0) -> None:
        self.url = rdc_url.rstrip("/") + "/v2/authorization/invocations:check"
        self.tenant = tenant
        self.agent_id = agent_id
        self._client = httpx.AsyncClient(transport=transport, timeout=timeout, trust_env=False)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def verify(self, headers: Mapping[str, str], conversation_id: str = "") -> Caller:
        """``conversation_id`` (the call's A2A contextId) is recorded with RDC's audit entry of this check."""
        h = {k.lower(): v for k, v in headers.items()}
        user_id, bearer = h.get(USER_HEADER, "").strip(), h.get(TOKEN_HEADER, "").strip()
        if not user_id or not bearer.startswith("Bearer "):
            raise CallerRejected("IDENTITY_MISSING", "这次调用没有带用户身份，只接受经 Agent Gateway 转来的调用")
        check = {"requestId": str(uuid.uuid4()), "targetAgentIds": [self.agent_id], "operation": "invoke"}
        if conversation_id:
            check["conversationId"] = conversation_id[:256]
        try:
            r = await self._client.post(self.url, json=check, headers={
                "x-tenant-id": self.tenant, USER_HEADER: user_id, TOKEN_HEADER: bearer})
        except httpx.HTTPError as exc:
            raise CallerRejected("IAM_UNAVAILABLE", f"无法向 Agent Bus 核验身份：{type(exc).__name__}") from exc
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code != 200:
            code = str(body.get("code") or body.get("error") or f"HTTP_{r.status_code}")
            raise CallerRejected(code, f"Agent Bus 没有核验通过这个用户身份（{code}）")
        result = next((x for x in body.get("results") or [] if x.get("agentId") == self.agent_id), None)
        if body.get("userId") != user_id or not result or result.get("allowed") is not True:
            raise CallerRejected("NOT_ADMITTED", "这个用户的角色不能使用本专家")
        roles = tuple(str(x) for x in body.get("roles") or [])
        username = str(token_claims(bearer).get("preferred_username") or "")
        return Caller(user_id=user_id, username=username, roles=roles)
