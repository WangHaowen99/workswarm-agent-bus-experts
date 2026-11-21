"""Readiness check of a saved team (contracts §4 /teams/{id}/check, /checks/{id}).

Per member: ready = at least one online instance and the card digest saved with
the team still matches; offline = no online instance; changed = the expert's
card moved since the team was saved. An offline seat gets a one-branch
re-exploration among the experts competing for the same seat (e.g. chart ->
visualizer); a hit marks the member `replaced`. `apply` keeps the replacement
for this run only (once) or writes it into the team (update).

check.event payload, always with check_id and seq:
  check.start   {team_id, stations}
  member        {station, agent_id, status, online, machine, detail}
  branch.start  {station, branch_id, replacing}       then the explore types
                (station.start, candidate, trial.*, decision, station.done) for that branch
  member        {station, agent_id, status:"replaced", replacement}
  check.done    {state, roster, pending_decision}
  check.applied {mode, team_id}
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .catalog import STATIONS
from .events import EventBus
from .explore import Branch, ExploreService
from .registry import Registry
from .teams import TeamStore


@dataclass
class MemberCheck:
    station: str
    agent_id: str
    display_name: str
    avatar: str
    reason: str = ""
    status: str = "checking"
    replacement: dict[str, Any] | None = None
    detail: str = ""

    def view(self) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "display_name": self.display_name, "avatar": self.avatar,
                "status": self.status, "replacement": self.replacement, "detail": self.detail}


@dataclass
class Check:
    check_id: str
    team_id: str
    members: list[MemberCheck]
    state: str = "running"  # running | done | applied
    roster: list[dict[str, Any]] | None = None
    applied: str | None = None
    branches: list[Branch] = field(default_factory=list)
    goal: str = ""  # the user's request this check prepares a team for (from check_team)
    seq: int = 0
    created_at: float = field(default_factory=time.time)
    done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    def stations(self) -> list[str]:
        seen: list[str] = []
        for m in self.members:
            if m.station not in seen:
                seen.append(m.station)
        return seen

    def view(self) -> dict[str, Any]:
        return {"check_id": self.check_id, "team_id": self.team_id, "state": self.state, "applied": self.applied,
                "stations": [{"station": s, "members": [m.view() for m in self.members if m.station == s]}
                             for s in self.stations()],
                "branches": [b.view() for b in self.branches], "roster": self.roster}


class CheckService:
    def __init__(self, bus: EventBus, registry: Registry, teams: TeamStore, explore: ExploreService) -> None:
        self.bus = bus
        self.registry = registry
        self.teams = teams
        self.explore = explore
        self.checks: dict[str, Check] = {}

    async def sleep(self, seconds: float) -> None:
        pace = self.explore.builtin.pace
        if pace > 0:
            await asyncio.sleep(seconds * pace)

    def start(self, team: dict[str, Any], goal: str = "") -> Check:
        members = [MemberCheck(s["station"], m["agent_id"], m.get("display_name") or m["agent_id"],
                               m.get("avatar") or "", m.get("reason") or "")
                   for s in team.get("stations", []) for m in s.get("members", [])]
        check = Check(check_id="chk-" + uuid.uuid4().hex[:10], team_id=team["id"], members=members, goal=goal.strip()[:2000])
        self.checks[check.check_id] = check
        self.explore.spawn(self._drive(check, team))
        return check

    async def _drive(self, check: Check, team: dict[str, Any]) -> None:
        emit = self.explore.emitter("check.event", "check_id", check.check_id, check)
        saved = {m["agent_id"]: m.get("card_digest") or "" for s in team.get("stations", []) for m in s.get("members", [])}
        emit("check.start", team_id=check.team_id, stations=check.stations())
        reg = self.registry
        for m in check.members:
            emit("member", station=m.station, agent_id=m.agent_id, status="checking", online=0, machine="", detail="")
            await self.sleep(0.25)
            live = reg.online_instances(m.agent_id)
            now_digest = reg.agents[m.agent_id].digest if m.agent_id in reg.agents else ""
            if not live:
                m.status, m.detail = "offline", "没有在线实例"
            elif saved.get(m.agent_id) and now_digest and saved[m.agent_id] != now_digest:
                m.status, m.detail = "changed", "能力卡片和保存时不一致"
            else:
                m.status, m.detail = "ready", f"{len(live)} 个实例在线"
            emit("member", station=m.station, agent_id=m.agent_id, status=m.status, online=len(live),
                 machine=live[0].machine if live else "", detail=m.detail)
            await self.sleep(0.3)
        members = {m.agent_id for m in check.members}
        for m in [m for m in check.members if m.status == "offline"]:
            branch = Branch(station=m.station, branch_id=f"r{len(check.branches) + 1}")
            check.branches.append(branch)
            emit("branch.start", station=m.station, branch_id=branch.branch_id, replacing=m.agent_id)
            explorer = await self.explore.pick()
            chosen = await explorer.explore_seat(branch, emit, reg.profile(m.agent_id), members - {m.agent_id})
            if chosen:
                c = chosen[0]
                live = reg.online_instances(c.agent_id)
                m.status = "replaced"
                m.replacement = {"agent_id": c.agent_id, "display_name": c.display_name, "avatar": c.avatar,
                                 "machine": live[0].machine if live else "", "reason": c.reason}
                members.add(c.agent_id)
                emit("member", station=m.station, agent_id=m.agent_id, status="replaced", replacement=m.replacement)
            else:
                m.detail = "离线，没有可顶替的在线专家"
                emit("member", station=m.station, agent_id=m.agent_id, status="offline", online=0, machine="",
                     detail=m.detail)
        check.roster = self.roster(check)
        check.state = "done"
        emit("check.done", state=check.state, roster=check.roster, pending_decision=self.pending_decision(check))
        check.done.set()

    @staticmethod
    def roster(check: Check) -> list[dict[str, Any]]:
        out = []
        for m in check.members:
            if m.status in ("ready", "changed"):
                out.append({"station": m.station, "agent_id": m.agent_id, "display_name": m.display_name,
                            "avatar": m.avatar, "reason": m.reason})
            elif m.status == "replaced" and m.replacement:
                r = m.replacement
                out.append({"station": m.station, "agent_id": r["agent_id"], "display_name": r["display_name"],
                            "avatar": r["avatar"], "reason": r["reason"]})
        return out

    @staticmethod
    def pending_decision(check: Check) -> bool:
        return check.applied is None and any(m.status in ("replaced", "changed") for m in check.members)

    async def wait(self, check_id: str, timeout: float = 600.0) -> Check:
        check = self.checks[check_id]
        try:
            await asyncio.wait_for(asyncio.shield(check.done.wait()), timeout=timeout)
        except TimeoutError:
            pass
        return check

    def apply(self, check_id: str, mode: str) -> dict[str, Any]:
        check = self.checks[check_id]
        if mode not in ("once", "update"):
            raise ValueError("mode must be once or update")
        if not check.done.is_set():
            raise RuntimeError("check is still running")
        team = self.teams.get(check.team_id)
        if mode == "update" and team is not None:
            by_agent = {m.agent_id: m for m in check.members}
            for s in team.get("stations", []):
                for i, member in enumerate(s.get("members", [])):
                    m = by_agent.get(member["agent_id"])
                    if m is None:
                        continue
                    if m.status == "replaced" and m.replacement:
                        r = m.replacement
                        s["members"][i] = {"agent_id": r["agent_id"], "display_name": r["display_name"],
                                           "avatar": r["avatar"], "reason": r["reason"],
                                           "card_digest": self.registry.profile(r["agent_id"]).digest}
                    elif m.status == "changed":
                        member["card_digest"] = self.registry.profile(m.agent_id).digest
            team["stations"] = [s for s in team["stations"] if s.get("members")]
            team["stations"].sort(key=lambda s: STATIONS.index(s["station"]) if s["station"] in STATIONS else 99)
            self.teams.update(team)
            self.bus.publish("team.saved", {"team": team})
        check.applied, check.state = mode, "applied"
        self.explore.emitter("check.event", "check_id", check.check_id, check)("check.applied", mode=mode,
                                                                               team_id=check.team_id)
        return {"ok": True, "mode": mode, "team_id": check.team_id, "roster": check.roster}
