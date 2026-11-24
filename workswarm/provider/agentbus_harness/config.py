"""Provider configuration (frozen; unknown keys are rejected).

An openJiuwen team spawning a third-party provider member hands over only the
keys every provider shares (``cwd``, ``env``, ``skills`` ...). Those are
accepted and ignored; the settings come from ``AGENTBUS_*`` variables in that
``env`` mapping (which already contains the host process environment), then
from this process's environment.

The expert agent id is, in order: the ``agent_id`` key, ``EXPERT_AGENT_ID``
(set per member by a patched WorkSwarm for expert-team members),
``AGENTBUS_AGENT_ID``, and finally the member name the team gives the member.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from typing import Any
from collections.abc import Mapping

ENV_PREFIX = "AGENTBUS_"
EXPERT_AGENT_ID_ENV = "EXPERT_AGENT_ID"

# Keys an openJiuwen host hands every provider package; this provider has no use for them.
HOST_KEYS = frozenset(
    {
        "cwd",
        "inherit_process_env",
        "skills",
        "skill_conflict",
        "cli_path",
        "system_prompt_mode",
        "model",
        "effort",
        "fallback_model",
    }
)

# Config field -> variable name after the prefix.
ENV_FALLBACKS = {
    "caller_config": "CALLER_CONFIG",
    "user_login": "USER_LOGIN",
    "service_url": "SERVICE_URL",
    "failover_wait_s": "FAILOVER_WAIT_S",
    "read_idle_timeout_s": "READ_IDLE_TIMEOUT_S",
    "query_timeout_s": "QUERY_TIMEOUT_S",
}
FLOAT_FIELDS = ("failover_wait_s", "probe_interval_s", "connect_timeout_s", "read_idle_timeout_s", "query_timeout_s")


@dataclass(frozen=True)
class AgentBusConfig:
    """How this member reaches its expert.

    ``caller_config`` names the bus client file written by ``busctl.py clients``
    (``gateway_url, token_url, client_id, client_secret, subject`` plus
    ``rdc_url, registry_token, tenant``); the secret never lives in this object.
    ``user_login`` names the login file ``busctl.py login <user>`` writes; when
    set, expert calls carry that person's token instead of the client's own.
    """

    agent_id: str = ""
    caller_config: str = ""
    user_login: str = ""
    service_url: str = "http://127.0.0.1:18300"
    # RDC drops an instance 15 s after its last heartbeat; a failed call waits at
    # most this long for the Gateway to stop routing to the dead instance.
    failover_wait_s: float = 15.0
    probe_interval_s: float = 1.0
    connect_timeout_s: float = 10.0
    # No SSE line for this long counts as a broken stream.
    read_idle_timeout_s: float = 300.0
    # A broken stream whose expert is still online is queried (GetTask) this long before it counts as unknown.
    query_timeout_s: float = 300.0
    env: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)

    def getenv(self, name: str) -> str:
        return self.env.get(name) or os.environ.get(name, "")

    def resolve_agent_id(self, member_name: str) -> str:
        return (
            self.agent_id or self.getenv(EXPERT_AGENT_ID_ENV) or self.getenv(ENV_PREFIX + "AGENT_ID") or member_name
        ).strip()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> AgentBusConfig:
        data = {k: v for k, v in dict(raw or {}).items() if k not in HOST_KEYS}
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown agentbus config keys: {', '.join(unknown)}")
        env = {str(k): str(v) for k, v in dict(data.get("env") or {}).items()}
        data["env"] = env
        for key, suffix in ENV_FALLBACKS.items():
            if data.get(key) in (None, ""):
                value = env.get(ENV_PREFIX + suffix) or os.environ.get(ENV_PREFIX + suffix, "")
                if value:
                    data[key] = value
        for key in FLOAT_FIELDS:
            if key in data:
                data[key] = float(data[key])
                if data[key] < 0 or (key != "failover_wait_s" and data[key] == 0):
                    raise ValueError(f"agentbus config {key} must be positive")
        if data.get("service_url"):
            data["service_url"] = str(data["service_url"]).rstrip("/")
        return cls(**data)
