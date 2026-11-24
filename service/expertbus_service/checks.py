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

A team saved with ``steps`` (contracts §9.6) is checked step by step: every step goes
through the three gates again (selection.py, always the built-in rules), so the check
is a selection of its own (selection_id = check_id). Per step:
  member        {station, step, agent_id, status:"checking", ...}
  branch.start  {station, branch_id, step, capability, replacing}
                then the step events of explore.py (station.start, candidate, evidence, rank,
                decision, station.done)
  member        {station, step, agent_id, status, online, machine, detail, replacement}
status: ready (the rules pick the saved member again), changed (same, card moved),
replaced (the rules now pick someone else), offline (nobody passes; detail says why).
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
from .initiator import Initiator, InitiatorError, verify
from .registry import Registry
from .selection import Selection, Step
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
    step: str = ""  # step mode: the saved step's key

    def view(self) -> dict[str, Any]:
        v = {"agent_id": self.agent_id, "display_name": self.display_name, "avatar": self.avatar,
             "status": self.status, "replacement": self.replacement, "detail": self.detail}
        if self.step:
            v["step"] = self.step
        return v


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
    steps: list[dict[str, Any]] | None = None  # step mode: the saved steps
    initiator: Initiator | None = None
    selection: Selection | None = field(default=None, repr=False)
    _token: str | None = field(default=None, repr=False)  # the initiator's token until the selection takes it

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
                "branches": [b.view() for b in self.branches], "roster": self.roster} | self._step_view()

    def _step_view(self) -> dict[str, Any]:
        if self.steps is None:
            return {}
        v: dict[str, Any] = {"selection_id": self.check_id}
        if self.selection is not None:
            v["steps"] = self.selection.record_steps()
            v["branches"] = self.selection.stations()
        return v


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

    def start(self, team: dict[str, Any], goal: str = "", initiator: Initiator | None = None,
              initiator_token: str | None = None) -> Check:
        """Check a saved team. A team saved with ``steps`` is re-selected step by step (§9.6); the token is the
        initiator's login token (memory only), verified in the background when ``initiator`` is not given."""
        if isinstance(team.get("steps"), list) and team["steps"]:
            members = []
            for st in team["steps"]:
                m = st.get("chosen") if isinstance(st.get("chosen"), dict) else {}
                members.append(MemberCheck(str(st.get("title") or st.get("key") or ""), str(m.get("agent_id") or ""),
                                           m.get("display_name") or m.get("agent_id") or "", m.get("avatar") or "",
                                           m.get("reason") or "", step=str(st.get("key") or "")))
            check = Check(check_id="chk-" + uuid.uuid4().hex[:10], team_id=team["id"], members=members,
                          goal=goal.strip()[:2000], steps=[dict(st) for st in team["steps"]], initiator=initiator)
            check._token = (initiator_token or "").strip() or None
            self.checks[check.check_id] = check
            self.explore.spawn(self._drive_steps(check, team))
            return check
        members = [MemberCheck(s["station"], m["agent_id"], m.get("display_name") or m["agent_id"],
                               m.get("avatar") or "", m.get("reason") or "")
                   for s in team.get("stations", []) for m in s.get("members", [])]
        check = Check(check_id="chk-" + uuid.uuid4().hex[:10], team_id=team["id"], members=members, goal=goal.strip()[:2000])
        self.checks[check.check_id] = check
        self.explore.spawn(self._drive(check, team))
        return check

    async def _drive_steps(self, check: Check, team: dict[str, Any]) -> None:
        """Every saved step through the three gates again; the rules may keep, change or replace its member."""
        emit = self.explore.emitter("check.event", "check_id", check.check_id, check)
        selections = self.explore.selections
        token, check._token = check._token, None
        steps: list[Step] = []
        error = ""
        try:
            if selections is None:
                raise ValueError("服务没有加载能力目录，不能按步骤检查")
            steps = self.explore.parse_steps([{k: st.get(k) for k in ("key", "title", "capability", "depends_on", "duty")}
                                              for st in check.steps or []])
            if token and check.initiator is None:
                try:
                    check.initiator = await verify(token, selections.verifier)
                except InitiatorError as exc:
                    token, error = None, f"发起人令牌没有核验通过（{exc.code}），按没有发起人处理"
        except ValueError as exc:
            error = str(exc)
        emit("check.start", team_id=check.team_id, stations=[m.station for m in check.members],
             steps=[m.step for m in check.members], selection_id=check.check_id)
        if not steps or selections is None:
            for m in check.members:
                m.status, m.detail = "offline", error or "保存的步骤不可用"
                emit("member", station=m.station, step=m.step, agent_id=m.agent_id, status=m.status, online=0,
                     machine="", detail=m.detail)
            check.roster, check.state = [], "done"
            emit("check.done", state=check.state, roster=check.roster, pending_decision=False)
            check.done.set()
            return
        branch_ids = {s.key: f"r{i + 1}" for i, s in enumerate(steps)}
        sel = selections.open(check.check_id, "check", check.goal or str(team.get("description") or ""), steps,
                              check.initiator, token, emit, branch_ids)
        if error:
            sel.record["notes"].append(error)
        check.selection = sel
        # the card digests saved with the team (its station-shaped member list) tell a moved card ("changed")
        saved = {m.get("agent_id"): m.get("card_digest") or "" for st in team.get("stations") or []
                 for m in st.get("members") or []}
        reg = self.registry
        try:
            for s in steps:
                m = next(x for x in check.members if x.step == s.key)
                emit("member", station=m.station, step=m.step, agent_id=m.agent_id, status="checking", online=0,
                     machine="", detail="")
                emit("branch.start", station=s.title, branch_id=branch_ids[s.key], step=s.key,
                     capability=s.capability, replacing=m.agent_id)
                rec = await selections.finalize(sel, s.key)
                ch = rec.get("chosen")
                if ch is None:
                    m.status, m.detail = "offline", rec.get("unfilled") or "没有候选过三关"
                elif ch["agent_id"] == m.agent_id:
                    digest = saved.get(m.agent_id) or ""
                    now = reg.agents[m.agent_id].digest if m.agent_id in reg.agents else ""
                    m.status = "changed" if digest and now and digest != now else "ready"
                    m.detail = "能力卡片和保存时不一致" if m.status == "changed" else "按规则仍选它"
                else:
                    live = reg.online_instances(ch["agent_id"])
                    reason = next((c["reason"] for c in rec["candidates"] if c["agent_id"] == ch["agent_id"]), "")
                    m.status = "replaced"
                    m.replacement = {"agent_id": ch["agent_id"], "display_name": ch["display_name"],
                                     "avatar": ch["avatar"], "machine": live[0].machine if live else "",
                                     "reason": reason, "family": ch["family"], "version": ch["version"]}
                live = reg.online_instances(m.agent_id) if m.agent_id else []
                emit("member", station=m.station, step=m.step, agent_id=m.agent_id, status=m.status,
                     online=len(live), machine=live[0].machine if live else "", detail=m.detail,
                     replacement=m.replacement)
                await self.sleep(0.3)
        finally:
            selections.close(sel, explorer="built-in")
        check.roster = sel.roster()
        check.state = "done"
        emit("check.done", state=check.state, roster=check.roster, pending_decision=self.pending_decision(check))
        check.done.set()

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
        if mode == "update" and team is not None and check.steps is not None:
            self._update_steps(team, check)
            self.teams.update(team)
            self.bus.publish("team.saved", {"team": team})
        elif mode == "update" and team is not None:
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

    def _update_steps(self, team: dict[str, Any], check: Check) -> None:
        """Write the check's outcome into a step team: each step's ``chosen`` is who the rules picked now."""
        by_step = {m.step: m for m in check.members}
        picked = {st["key"]: st.get("chosen") for st in (check.selection.record_steps() if check.selection else [])}
        for st in team.get("steps") or []:
            m = by_step.get(st.get("key"))
            if m is None or st.get("key") not in picked:
                continue
            if m.status == "replaced" and m.replacement:
                ch = picked[st["key"]] or {}
                st["chosen"] = {k: ch.get(k) for k in ("agent_id", "family", "version", "display_name", "avatar")}
        reasons = {r["step"]: r.get("reason") or "" for r in check.roster or []}
        team["stations"] = step_stations(team["steps"], reasons, self.registry)


def step_stations(steps: list[dict[str, Any]], reasons: dict[str, str], registry: Registry) -> list[dict[str, Any]]:
    """The station-shaped member list of a step team (one entry per step title), for the views that read it."""
    out: list[dict[str, Any]] = []
    for st in steps:
        ch = st.get("chosen")
        if not isinstance(ch, dict) or not ch.get("agent_id"):
            continue
        entry = next((x for x in out if x["station"] == st.get("title")), None)
        if entry is None:
            entry = {"station": st.get("title"), "members": []}
            out.append(entry)
        entry["members"].append({"agent_id": ch["agent_id"], "display_name": ch.get("display_name"),
                                 "avatar": ch.get("avatar"), "reason": reasons.get(str(st.get("key")), ""),
                                 "card_digest": registry.profile(ch["agent_id"]).digest})
    return out
