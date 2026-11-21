"""Expert roles. A role turns one request into a stream of stream-profile events.

``run`` yields event dicts (see stream_profile) and ends with
``{"type": "final", "text": ..., "result": {...}}``.
"""
from __future__ import annotations

import importlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator


@dataclass
class Role:
    agent_id: str
    display_name: str
    description: str
    skills: list[dict[str, Any]] = field(default_factory=list)
    version: str = "1.0.0"
    avatar: str = ""
    category: str = ""
    config: dict[str, Any] = field(default_factory=dict)

    async def run(self, user_input: str, metadata: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        raise NotImplementedError
        yield {}  # pragma: no cover


ROLE_MODULES = {
    "demo": "expertbus_expert.roles.demo",
}


def load_role(name: str, config_path: str | None = None) -> Role:
    config = json.loads(Path(config_path).read_text(encoding="utf-8")) if config_path else {}
    module = importlib.import_module(ROLE_MODULES[name])
    return module.create(config)
