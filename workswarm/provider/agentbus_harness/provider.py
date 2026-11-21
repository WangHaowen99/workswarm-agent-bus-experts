"""Provider factory (entry point ``openjiuwen.harness_providers: agentbus``).

Install into WorkSwarm: build the wheel (``build.sh``), upload it under
Settings -> custom agents (``POST /file-api/external-cli/custom-agents``, field
``wheel``), enable it for the team (``modes.team.jiuwen_team.external_cli_agents``
gets ``{cli_agent: agentbus}``), and export ``AGENTBUS_CALLER_CONFIG`` (plus
optionally ``AGENTBUS_SERVICE_URL``) in WorkSwarm's environment. A team leader
then spawns members with ``cli_agent="agentbus"`` and ``member_name`` = expert
agent id.
"""

from __future__ import annotations

from typing import Any

from openjiuwen.harness_protocol import HarnessCard, JsonObject

from .config import AgentBusConfig
from .harness import AGENTBUS_CARD, AgentBusHarness


class AgentBusProvider:
    """Validate configuration and create an unstarted Agent Bus member harness."""

    @property
    def card(self) -> HarnessCard:
        return AGENTBUS_CARD

    @staticmethod
    def create(config: JsonObject) -> AgentBusHarness:
        return AgentBusHarness(AgentBusConfig.from_mapping(config))

    def model_config(self, choice: Any, *, fallback: Any = None) -> JsonObject:
        """``ModelConfigProvider`` hook: the expert runs its own model; any team choice is ignored."""
        del choice, fallback
        return {}


__all__ = ["AgentBusProvider"]
