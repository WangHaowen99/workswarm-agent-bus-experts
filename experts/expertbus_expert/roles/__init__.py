"""Expert roles. A role turns one request into a stream of stream-profile events.

``run`` yields event dicts (see stream_profile) and ends with
``{"type": "final", "text": ..., "result": {...}}``. A role that sets
``requires_caller`` only runs for a caller the host has verified with Agent Bus
(see caller.py) and gets it as ``caller``; other roles get ``None``.
"""
from __future__ import annotations

import importlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

if TYPE_CHECKING:
    from ..caller import Caller


@dataclass
class Role:
    agent_id: str
    display_name: str
    description: str
    skills: list[dict[str, Any]] = field(default_factory=list)
    version: str = "1.0.0"
    avatar: str = ""
    category: str = ""
    publisher: str = ""
    config: dict[str, Any] = field(default_factory=dict)
    requires_caller: bool = False

    async def load(self) -> None:
        """Load models, data and tools before the instance starts serving."""

    async def run(self, user_input: str, metadata: dict[str, Any],
                  caller: "Caller | None" = None) -> AsyncIterator[dict[str, Any]]:
        raise NotImplementedError
        yield {}  # pragma: no cover


EXPERT_IDS = ("material", "finance-analyst", "fin-insight", "risk-analyst", "capital-analyst", "chart", "visualizer",
              "writer", "numeric-checker", "citation-checker", "editor-in-chief", "disclosure-officer")
ROLE_MODULES = {
    "demo": "expertbus_expert.roles.demo",
    "customer-data": "expertbus_expert.roles.customer",
    **{rid: "expertbus_expert.roles.experts" for rid in EXPERT_IDS},
}


def load_role(name: str, config_path: str | None = None, **overrides: Any) -> Role:
    if name not in ROLE_MODULES:
        raise SystemExit(f"unknown role {name!r}; choose from {', '.join(ROLE_MODULES)}")
    config = json.loads(Path(config_path).read_text(encoding="utf-8")) if config_path else {}
    config.update({k: v for k, v in overrides.items() if v is not None})
    module = importlib.import_module(ROLE_MODULES[name])
    return module.create({"role": name, **config})
