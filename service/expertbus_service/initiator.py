"""Who sent the task: verify the initiator's login token with RDC (contracts §9.3).

The WorkSwarm side adds ``Authorization: Bearer <the logged-in person's token>``
to its MCP requests. The token is not taken as is: like an expert does with the
headers the Gateway forwards (experts/expertbus_expert/caller.py), the service
asks RDC (``POST /v2/authorization/invocations:check``) to verify it against
the identity provider. RDC answers with the verified user id and roles, and,
per target expert, whether that person may call it -- the "granted" gate of
the selection rules (§9.4).

The token itself is a secret: it is held in memory for one selection, never
written to disk and never logged. Only ``Initiator`` (id, login name, roles)
goes into the selection record.
"""
from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

CHECK_PATH = "/v2/authorization/invocations:check"
MAX_TARGETS = 64  # RDC: targetAgentIds must contain 1..64 ids
# RDC records the operation in its audit; "select" lists these checks as 选人 (experts verifying a call use "invoke")
OPERATION = "select"
# RDC needs at least one target to verify a token; this id is never registered, so it is never admitted.
PROBE_TARGET = "expert-bus-initiator-probe"


@dataclass(frozen=True)
class Initiator:
    user_id: str
    username: str
    roles: tuple[str, ...] = ()
    display_name: str = ""  # the person's name for people to read; the login name when the token carries none

    def view(self) -> dict[str, Any]:
        return {"user_id": self.user_id, "username": self.username, "display_name": self.display_name or self.username,
                "roles": list(self.roles)}


class InitiatorError(Exception):
    """The token does not identify a person. ``code`` is stable, ``str()`` is for people."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def token_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT, unchecked. Only its subject is used before RDC verified the token
    (RDC rejects a token whose subject differs from x-user-id); everything else is read after."""
    parts = token.removeprefix("Bearer ").strip().split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def person_name(claims: dict[str, Any]) -> str:
    """The OIDC ``name`` claim (the identity provider's full name of the user), else given and family name."""
    name = claims.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    parts = [claims.get(k) for k in ("given_name", "family_name")]
    return " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())


class InitiatorVerifier:
    """Asks RDC about one person's token. Stateless apart from the HTTP client."""

    def __init__(self, rdc_url: str, tenant: str, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 5.0) -> None:
        self.url = rdc_url.rstrip("/") + CHECK_PATH
        self.tenant = tenant
        self.http = httpx.AsyncClient(trust_env=False, transport=transport, timeout=timeout)

    async def _check(self, token: str, targets: list[str]) -> dict[str, Any]:
        token = token.removeprefix("Bearer ").strip()
        subject = str(token_claims(token).get("sub") or "")
        if not token or not subject:
            raise InitiatorError("TOKEN_MALFORMED", "发起人令牌不是可识别的登录令牌")
        try:
            r = await self.http.post(self.url, json={"requestId": str(uuid.uuid4()), "targetAgentIds": targets,
                                                     "operation": OPERATION},
                                     headers={"x-tenant-id": self.tenant, "x-user-id": subject,
                                              "x-origin-authorization": "Bearer " + token})
        except httpx.HTTPError as exc:
            raise InitiatorError("IAM_UNAVAILABLE", f"无法向 Agent Bus 核验发起人：{type(exc).__name__}") from exc
        try:
            body = r.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if r.status_code != 200:
            code = str(body.get("code") or f"HTTP_{r.status_code}")
            raise InitiatorError(code, f"Agent Bus 没有核验通过发起人令牌（{code}）")
        if body.get("userId") != subject:
            raise InitiatorError("SUBJECT_MISMATCH", "Agent Bus 核验出的用户和令牌不一致")
        return body

    async def verify(self, token: str) -> Initiator:
        body = await self._check(token, [PROBE_TARGET])
        claims = token_claims(token)  # RDC has just verified exactly this token: its claims are authentic
        username = str(claims.get("preferred_username") or "")
        return Initiator(user_id=str(body["userId"]), username=username,
                         roles=tuple(str(x) for x in body.get("roles") or []),
                         display_name=person_name(claims) or username)

    async def granted(self, token: str, agent_ids: list[str]) -> dict[str, bool]:
        """Per expert: may this person call it (RDC admission). Anything but an explicit allow is False."""
        out: dict[str, bool] = {}
        ids = list(dict.fromkeys(a for a in agent_ids if a))
        for i in range(0, len(ids), MAX_TARGETS):
            chunk = ids[i:i + MAX_TARGETS]
            body = await self._check(token, chunk)
            results = {str(x.get("agentId")): x for x in body.get("results") or [] if isinstance(x, dict)}
            for a in chunk:
                out[a] = (results.get(a) or {}).get("allowed") is True
        return out

    async def close(self) -> None:
        await self.http.aclose()


_default: InitiatorVerifier | None = None


def configure(verifier: InitiatorVerifier | None) -> None:
    """The verifier ``verify`` uses when none is passed (set by the service at start-up)."""
    global _default
    _default = verifier


def default() -> InitiatorVerifier | None:
    return _default


async def verify(token: str, verifier: InitiatorVerifier | None = None) -> Initiator:
    """Verify an initiator token with RDC; raises ``InitiatorError`` when it does not identify a person."""
    v = verifier or _default
    if v is None:
        raise InitiatorError("NOT_CONFIGURED", "服务没有配置 RDC，无法核验发起人")
    return await v.verify(token)
