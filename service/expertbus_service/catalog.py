"""Read expert profiles out of AgentCards (contracts §1, §2, §9.2) and the capability catalog (§9.1).

A card is untrusted input: every field is optional and malformed JSON yields a
bare profile. The §1 table is only a fallback for cards that do not (yet) carry
the profile extension or station tags.

The capability catalog is platform data (service/capabilities.json). ``review``
is the platform check of a card against it (§9.2): an expert that fails it is
still listed, but the selection rules never pick it.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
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
    "customer-data": ("客户资料专家", "查数", "Team-2"),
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
    # §9.2: skills[].id are capability ids; family/owner/contact/max_concurrency ride in the profile params
    capabilities: list[str] = field(default_factory=list)
    family: str = ""
    owner: str = ""
    contact: str = ""
    max_concurrency: int | None = None
    version: str = ""
    review: dict[str, Any] = field(default_factory=lambda: {"ok": False, "problems": ["名片还没有核对"]})

    def public(self) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "display_name": self.display_name, "avatar": self.avatar,
                "category": self.category, "description": self.description, "publisher": self.publisher,
                "stations": list(self.stations), "tasks": [dict(t) for t in self.tasks],
                "family": self.family or self.agent_id, "version": self.version, "owner": self.owner,
                "capabilities": list(self.capabilities),
                "review": {"ok": bool(self.review.get("ok")), "problems": list(self.review.get("problems") or [])}}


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
    capabilities: list[str] = []
    for skill in card.get("skills") or []:
        if not isinstance(skill, dict):
            continue
        tags = [t for t in skill.get("tags") or [] if isinstance(t, str)]
        tasks.append({"id": _str(skill.get("id")), "name": _str(skill.get("name")),
                      "description": _str(skill.get("description"))})
        if _str(skill.get("id")) and _str(skill.get("id")) not in capabilities:
            capabilities.append(_str(skill.get("id")))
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
        capabilities=capabilities,
        family=_str(params.get("family")).strip() or agent_id,
        owner=_str(params.get("owner")).strip(),
        contact=_str(params.get("contact")).strip(),
        max_concurrency=_int(params.get("max_concurrency")),
        version=_str(card.get("version")).strip(),
    )


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and v >= 0:
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


# ---- capability catalog (§9.1) ---------------------------------------------------------------------

CAPABILITY_ID = re.compile(r"^[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)+@[1-9][0-9]*$")


@dataclass(frozen=True)
class Capability:
    id: str
    name: str
    kind: str  # data | process
    owner: str = ""
    family: str = ""  # data capabilities: the only expert family allowed to declare it
    check: bool = False  # a check step: a failed verdict triggers revise / re-check / review (§4.2)
    note: str = ""  # what the capability covers and what it does not, for whoever splits a task into steps

    def public(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "name": self.name, "kind": self.kind}
        if self.owner:
            out["owner"] = self.owner
        if self.family:
            out["family"] = self.family
        if self.check:
            out["check"] = True
        if self.note:
            out["note"] = self.note
        return out


@dataclass
class CapabilityCatalog:
    version: str = ""
    capabilities: dict[str, Capability] = field(default_factory=dict)

    def get(self, cap_id: str) -> Capability | None:
        return self.capabilities.get(cap_id)

    def __contains__(self, cap_id: object) -> bool:
        return cap_id in self.capabilities

    def name_of(self, cap_id: str) -> str:
        """The catalog name people read (「查客户资料」); the id itself when the catalog does not know it."""
        cap = self.capabilities.get(cap_id)
        return cap.name if cap else cap_id


def load_capabilities(path: Path | None) -> CapabilityCatalog:
    """The platform's capability catalog; a missing or unreadable file gives an empty catalog."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    items = raw.get("capabilities") if isinstance(raw.get("capabilities"), list) else []
    caps: dict[str, Capability] = {}
    for item in items:
        if not isinstance(item, dict) or not CAPABILITY_ID.match(_str(item.get("id"))):
            continue
        kind = _str(item.get("kind"))
        if kind not in ("data", "process"):
            continue
        if kind == "data" and not _str(item.get("family")):
            continue  # a data capability without its family could never be served
        caps[item["id"]] = Capability(id=item["id"], name=_str(item.get("name")) or item["id"], kind=kind,
                                      owner=_str(item.get("owner")), family=_str(item.get("family")),
                                      check=item.get("check") is True, note=_str(item.get("note")).strip())
    return CapabilityCatalog(version=_str(raw.get("version")), capabilities=caps)


def review(profile: Profile, catalog: CapabilityCatalog) -> dict[str, Any]:
    """Platform check of a card (§9.2): every capability id is in the catalog, a data capability is declared
    only by the family the catalog names, owner and version are set."""
    problems: list[str] = []
    if not profile.capabilities:
        problems.append("名片没有声明任何能力")
    for cap_id in profile.capabilities:
        cap = catalog.get(cap_id)
        if cap is None:
            problems.append(f"能力 {cap_id} 不在能力目录里")
        elif cap.kind == "data" and (profile.family or profile.agent_id) != cap.family:
            problems.append(f"数据类能力 {cap_id} 只能由 {cap.family} 族声明，名片的族是 {profile.family or profile.agent_id}")
    if not profile.owner:
        problems.append("名片没有填 owner（负责团队）")
    if not profile.version:
        problems.append("名片没有填 version")
    return {"ok": not problems, "problems": problems}


def version_key(version: str) -> tuple[tuple[int, int, str], ...]:
    """Orders card versions: dotted numbers compare as numbers ("1.10.0" > "1.9.2"); anything else as text."""
    parts = [p for p in re.split(r"[.\-+_]", version.strip().lstrip("vV")) if p]
    return tuple((0, int(p), "") if p.isdigit() else (-1, 0, p) for p in parts)


def compete(a: Profile, b: Profile) -> bool:
    """Two candidates of one station compete for a single seat."""
    if a.skill_keys & b.skill_keys:
        return True
    if a.agent_id in b.rival_tags or b.agent_id in a.rival_tags or (a.rival_tags & b.rival_tags):
        return True
    return any({a.agent_id, b.agent_id} <= pair for pair in RIVALS)


def order_key(agent_id: str) -> tuple[int, str]:
    return ORDER.get(agent_id, len(ORDER)), agent_id
