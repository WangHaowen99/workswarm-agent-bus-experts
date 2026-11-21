"""Read expert profiles out of AgentCards (contracts §1, §2).

A card is untrusted input: every field is optional and malformed JSON yields a
bare profile. The §1 table is only a fallback for cards that do not (yet) carry
the profile extension or station tags.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

PROFILE_EXTENSION = "urn:expert-bus:profile:v1"
STATIONS = ["查数", "分析", "图表", "写作", "核验", "主编"]

# agent_id -> (display name, station, avatar); contracts §1.
DIRECTORY: dict[str, tuple[str, str, str]] = {
    "material": ("资料专家", "查数", "Team-3"),
    "finance-analyst": ("财务分析专家", "分析", "Team-5"),
    "fin-insight": ("财务洞察专家", "分析", "Team-4"),
    "risk-analyst": ("风险分析专家", "分析", "Team-6"),
    "capital-analyst": ("资本分析专家", "分析", "Team-6"),
    "chart": ("图表专家", "图表", "Team-5"),
    "visualizer": ("可视化专家", "图表", "Team-4"),
    "writer": ("写作专家", "写作", "Team-3"),
    "numeric-checker": ("数值核验员", "核验", "Team-6"),
    "citation-checker": ("引用核验员", "核验", "Team-5"),
    "editor-in-chief": ("主编", "主编", "Team-4"),
    "disclosure-officer": ("披露专家", "披露", "Team-2"),
}
ORDER = {agent: i for i, agent in enumerate(DIRECTORY)}
# Experts that offer the same task under different publishers (§1): they compete for one seat.
RIVALS = [{"finance-analyst", "fin-insight"}, {"chart", "visualizer"}]


@dataclass
class Profile:
    agent_id: str
    display_name: str
    avatar: str = ""
    category: str = ""
    publisher: str = ""
    description: str = ""
    stations: list[str] = field(default_factory=list)
    tasks: list[dict[str, str]] = field(default_factory=list)
    skill_keys: set[str] = field(default_factory=set)  # station-tagged skill ids/names, for rivalry
    rival_tags: set[str] = field(default_factory=set)
    digest: str = ""

    def public(self) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "display_name": self.display_name, "avatar": self.avatar,
                "category": self.category, "description": self.description, "publisher": self.publisher,
                "stations": list(self.stations), "tasks": [dict(t) for t in self.tasks]}


def card_digest(card: dict[str, Any]) -> str:
    """sha256 of the card's capability content.

    supportedInterfaces (and the legacy url) carry the address of whichever
    instance registered last, so they differ between healthy instances of the
    same expert; they are left out so the digest only moves when the expert's
    declared behaviour (name, description, version, skills, profile) moves.
    """
    body = {k: v for k, v in card.items() if k not in ("supportedInterfaces", "url", "additionalInterfaces")}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def parse_card(agent_id: str, raw_json: str | None) -> Profile:
    try:
        card = json.loads(raw_json) if raw_json else {}
    except (TypeError, ValueError):
        card = {}
    if not isinstance(card, dict):
        card = {}
    fallback = DIRECTORY.get(agent_id)
    params: dict[str, Any] = {}
    caps = card.get("capabilities") if isinstance(card.get("capabilities"), dict) else {}
    for ext in caps.get("extensions") or []:
        if isinstance(ext, dict) and ext.get("uri") == PROFILE_EXTENSION and isinstance(ext.get("params"), dict):
            params = ext["params"]
    stations: list[str] = []
    tasks: list[dict[str, str]] = []
    keys: set[str] = set()
    rivals: set[str] = set()
    for skill in card.get("skills") or []:
        if not isinstance(skill, dict):
            continue
        tags = [t for t in skill.get("tags") or [] if isinstance(t, str)]
        tasks.append({"id": _str(skill.get("id")), "name": _str(skill.get("name")),
                      "description": _str(skill.get("description"))})
        tagged = False
        for tag in tags:
            if tag.startswith("station:"):
                tagged = True
                if tag[8:] and tag[8:] not in stations:
                    stations.append(tag[8:])
            elif tag.startswith(("rival:", "compete:", "seat:")):
                rivals.add(tag.split(":", 1)[1])
        if tagged:
            keys.update(k for k in ("id:" + _str(skill.get("id")), "name:" + _str(skill.get("name"))) if k[-1] != ":")
    if not stations and fallback:
        stations = [fallback[1]]
    return Profile(
        agent_id=agent_id,
        display_name=_str(params.get("display_name")) or (fallback[0] if fallback else agent_id),
        avatar=_str(params.get("avatar")) or (fallback[2] if fallback else ""),
        category=_str(params.get("category")),
        publisher=_str(params.get("publisher")),
        description=_str(card.get("description")),
        stations=stations, tasks=tasks, skill_keys=keys, rival_tags=rivals,
        digest=card_digest(card) if card else "",
    )


def compete(a: Profile, b: Profile) -> bool:
    """Two candidates of one station compete for a single seat."""
    if a.skill_keys & b.skill_keys:
        return True
    if a.agent_id in b.rival_tags or b.agent_id in a.rival_tags or (a.rival_tags & b.rival_tags):
        return True
    return any({a.agent_id, b.agent_id} <= pair for pair in RIVALS)


def order_key(agent_id: str) -> tuple[int, str]:
    return ORDER.get(agent_id, len(ORDER)), agent_id
