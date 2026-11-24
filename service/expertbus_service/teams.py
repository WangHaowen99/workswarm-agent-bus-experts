"""Saved expert teams (contracts §4 /teams, §9.6), persisted as one JSON file."""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .config import iso

STEP_KEYS = ("key", "title", "capability", "kind", "depends_on", "duty")
CHOSEN_KEYS = ("agent_id", "family", "version", "display_name", "avatar")


def team_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What a saved team keeps of its selection's steps: each step and who took it at which version.
    Candidates and evidence stay in the selection record; the readiness check selects again."""
    out = []
    for st in steps:
        ch = st.get("chosen")
        out.append({**{k: st.get(k) for k in STEP_KEYS},
                    "chosen": {k: ch.get(k) for k in CHOSEN_KEYS} if isinstance(ch, dict) else None})
    return out


class TeamStore:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.teams: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self.listeners: list[Callable[[], None]] = []  # called after every change
        if path and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self.teams = {t["id"]: t for t in raw.get("teams", []) if isinstance(t, dict) and t.get("id")}
            except (OSError, ValueError, KeyError):
                self.teams = {}

    def _changed(self) -> None:
        for fn in self.listeners:
            fn()

    def _flush(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"teams": list(self.teams.values())}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def list(self) -> list[dict[str, Any]]:
        return sorted(self.teams.values(), key=lambda t: t.get("created_at", ""), reverse=True)

    def get(self, ref: str) -> dict[str, Any] | None:
        """By id (or WorkSwarm's native package id eb-<id>), else by exact name (newest first)."""
        ref = ref.strip()
        if ref in self.teams:
            return self.teams[ref]
        if ref.startswith("eb-") and ref[3:] in self.teams:
            return self.teams[ref[3:]]
        return next((t for t in self.list() if t.get("name") == ref), None)

    def create(self, name: str, description: str, stations: list[dict[str, Any]],
               steps: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
        """``steps``: the selection's steps (§9.5) when the team was explored step by step."""
        team = {"id": "team-" + uuid.uuid4().hex[:8], "name": name, "description": description,
                "created_at": iso(time.time()), "source": "loop-forest", "stations": stations, **extra}
        if steps:
            team["steps"] = team_steps(steps)
        with self._lock:
            self.teams[team["id"]] = team
            self._flush()
        self._changed()
        return team

    def update(self, team: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            team["updated_at"] = iso(time.time())
            self.teams[team["id"]] = team
            self._flush()
        self._changed()
        return team

    def delete(self, team_id: str) -> bool:
        with self._lock:
            found = self.teams.pop(team_id, None) is not None
            if found:
                self._flush()
        if found:
            self._changed()
        return found
