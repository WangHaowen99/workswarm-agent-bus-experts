"""Team exploration: find, per station, the online experts that should take the seats.

Two explorers share one run model (contracts §4 /explore):
- RecruiterExplorer: the Loop Forest recruiter (127.0.0.1:18310) runs the search;
  this service mirrors its run and turns snapshot diffs into events.
- BuiltinExplorer: used when no recruiter answers. Per station it lists the
  candidates tagged `station:<工位>`, rejects offline ones, and when several
  online candidates compete for one seat it asks each the same trial question
  through the Gateway and scores the answers deterministically (trials.py).

explore.event payload (SSE `event: explore.event`), always with run_id and seq:
  run.start      {goal, stations, explorer}
  station.start  {station, branch_id}
  candidate      {station, branch_id, candidate}        candidate as in GET /explore/{id}
  trial.start    {station, branch_id, agent_id, question}
  trial.done     {station, branch_id, agent_id, trial, instance, machine}
  decision       {station, branch_id, agent_id, decision, reason}
  station.done   {station, branch_id, state, chosen:[agent_id]}
  run.done       {state, roster}
check.event uses the same station/candidate/trial/decision types keyed by check_id (see checks.py).

Step mode (contracts §9, ``start(goal, steps=...)``): one branch per step, chosen by the
selection rules (selection.py) instead of trials. Branch events carry ``station`` = the
step title plus ``step`` and ``capability``; no trial.* events. Per branch:
  station.start  {station, branch_id, step, capability}
  candidate      {station, branch_id, step, capability, candidate}
  evidence       {station, step, branch_id, capability, agent_id, gates, evidence}   one per candidate
  rank           {station, step, branch_id, capability, order:[agent_id], chosen, reason}
  decision       {station, branch_id, step, capability, agent_id, decision, reason}
  station.done   {station, branch_id, step, capability, state, chosen:[agent_id]}
The recruiter, when it supports steps, only writes the reasons: it asks the service for
each step's ranking (POST /api/selections/{run_id}/steps/{key}/rank) and the service
emits these events. Whatever it leaves open, the built-in explorer finishes by the same rules.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol
from collections.abc import Awaitable, Callable

import httpx

from .catalog import STATIONS, Profile, compete, order_key
from .config import iso
from .events import EventBus
from .gateway import GatewayClient
from .initiator import Initiator, verify
from .registry import Registry
from .selection import Selection, SelectionService, Step, validate_steps
from .trials import Trial, load_trials, score, trial_for

LOG = logging.getLogger("expertbus.explore")
Emit = Callable[..., None]


@dataclass
class Candidate:
    agent_id: str
    display_name: str
    avatar: str
    online: int
    total: int
    load: float
    trial: dict[str, Any] | None = None
    decision: str = "pending"
    reason: str = ""

    def view(self) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "display_name": self.display_name, "avatar": self.avatar,
                "online": self.online, "total": self.total, "load": self.load, "trial": self.trial,
                "decision": self.decision, "reason": self.reason}


@dataclass
class Branch:
    station: str
    branch_id: str
    state: str = "pending"  # pending | scanning | trial | done | empty
    candidates: list[Candidate] = field(default_factory=list)
    trial_started: set[str] = field(default_factory=set, repr=False)  # mirror bookkeeping (recruiter runs)
    step: str = ""  # step mode: the step key (station is then the step title)
    capability: str = ""

    def view(self) -> dict[str, Any]:
        return {"station": self.station, "branch_id": self.branch_id, "state": self.state,
                "candidates": [c.view() for c in self.candidates]}

    def chosen(self) -> list[Candidate]:
        return [c for c in self.candidates if c.decision == "chosen"]


@dataclass
class Run:
    run_id: str
    goal: str
    branches: list[Branch]
    state: str = "running"  # running | done | failed
    roster: list[dict[str, Any]] | None = None
    explorer: str = "built-in"
    error: str = ""
    created_at: float = field(default_factory=time.time)
    seq: int = 0
    done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    # step mode (§9.6); None for the six-station flow
    steps: list[dict[str, Any]] | None = None
    initiator: Initiator | None = None
    selection: Selection | None = field(default=None, repr=False)
    _steps: list[Step] = field(default_factory=list, repr=False)
    _token: str | None = field(default=None, repr=False)  # the initiator's token until the selection takes it

    def view(self) -> dict[str, Any]:
        v = {"run_id": self.run_id, "goal": self.goal, "state": self.state, "explorer": self.explorer,
             "created_at": iso(self.created_at), "stations": [b.view() for b in self.branches],
             "roster": self.roster, "error": self.error}
        if self.steps is not None:
            v["selection_id"] = self.run_id
            if self.selection is not None:
                v["stations"] = self.selection.stations()
                v["steps"] = self.selection.record_steps()
            else:
                v["steps"] = [{**s, "candidates": [], "chosen": None, "unfilled": None, "model_reason": None,
                               "model_overruled": False} for s in self.steps]
        return v

    def build_roster(self) -> list[dict[str, Any]]:
        return [{"station": b.station, "agent_id": c.agent_id, "display_name": c.display_name, "avatar": c.avatar,
                 "reason": c.reason} for b in self.branches for c in b.chosen()]


def new_branches(stations: list[str] | None) -> list[Branch]:
    picked = [s for s in (stations or STATIONS) if isinstance(s, str) and s]
    return [Branch(station=s, branch_id=f"b{i + 1}") for i, s in enumerate(picked)]


def step_branches(steps: list[Step]) -> list[Branch]:
    return [Branch(station=s.title, branch_id=f"b{i + 1}", step=s.key, capability=s.capability)
            for i, s in enumerate(steps)]


class Explorer(Protocol):
    name: str

    async def explore(self, run: Run, emit: Emit) -> None: ...

    async def explore_seat(self, branch: Branch, emit: Emit, seat: Profile, exclude: set[str]) -> list[Candidate]: ...


class BuiltinExplorer:
    name = "built-in"

    def __init__(self, registry: Registry, gateway: GatewayClient | None, trials_path=None, pace: float = 1.0) -> None:
        self.registry = registry
        self.gateway = gateway
        self.trials_path = trials_path
        self.pace = pace

    async def sleep(self, seconds: float) -> None:
        if self.pace > 0:
            await asyncio.sleep(seconds * self.pace)

    async def explore(self, run: Run, emit: Emit) -> None:
        for branch in run.branches:
            await self.explore_branch(branch, emit, run.goal)
            await self.sleep(0.3)

    async def explore_seat(self, branch: Branch, emit: Emit, seat: Profile, exclude: set[str]) -> list[Candidate]:
        """One-branch re-exploration for a seat whose member is offline (readiness check)."""
        return await self.explore_branch(branch, emit, "", seat=seat, exclude=exclude)

    async def explore_steps(self, run: Run, sel: Selection, selections: SelectionService) -> None:
        """Step mode: every step nobody closed yet goes through the three gates; template reasons."""
        await selections.complete(sel)

    async def explore_branch(self, branch: Branch, emit: Emit, goal: str, seat: Profile | None = None,
                             exclude: set[str] | frozenset[str] = frozenset()) -> list[Candidate]:
        reg = self.registry
        at = {"station": branch.station, "branch_id": branch.branch_id}
        branch.state = "scanning"
        emit("station.start", **at)
        await self.sleep(0.5)
        profiles = [p for p in reg.candidates(branch.station) if p.agent_id not in exclude]
        if seat is not None:
            profiles = [p for p in profiles if p.agent_id == seat.agent_id or compete(p, seat)]
        for p in profiles:
            online, total, load = reg.counts(p.agent_id)
            c = Candidate(p.agent_id, p.display_name, p.avatar, online, total, load)
            branch.candidates.append(c)
            emit("candidate", **at, candidate=c.view())
            await self.sleep(0.35)
        for c in branch.candidates:
            if c.online == 0:
                self._decide(c, "rejected", f"离线：0/{c.total} 个实例在线", emit, at)
                await self.sleep(0.25)
        live = [c for c in branch.candidates if c.online > 0 and c.decision == "pending"]
        if seat is not None:
            live = [c for c in live if c.agent_id != seat.agent_id]
            groups = [live] if live else []
        else:
            groups = self._seats(live)
        contested = [g for g in groups if len(g) > 1]
        if contested:
            branch.state = "trial"
            trials = load_trials(self.trials_path)
            await asyncio.gather(*(self._trial(c, trial_for(trials, branch.station), emit, at, goal)
                                   for g in contested for c in g))
        for g in groups:
            if len(g) == 1:
                c = g[0]
                tasks = "、".join(t["name"] for t in reg.profile(c.agent_id).tasks if t.get("name"))[:40]
                reason = f"在线 {c.online}/{c.total} · 负载 {round(c.load * 100)}%" + (f" · 能完成 {tasks}" if tasks else "")
                if seat is not None:
                    reason = f"顶替离线的{seat.display_name}：" + reason
                self._decide(c, "chosen", reason, emit, at)
            else:
                ranked = sorted(g, key=lambda c: (-(c.trial or {}).get("score", 0), c.load, order_key(c.agent_id)))
                win, rest = ranked[0], ranked[1:]
                ws = (win.trial or {}).get("score", 0)
                os_ = (rest[0].trial or {}).get("score", 0)
                if ws > os_:
                    lead = f"试答 {ws} 分，胜过{rest[0].display_name}的 {os_} 分"
                elif win.load < rest[0].load:
                    lead = f"试答同为 {ws} 分，负载更低"
                else:
                    lead = f"试答同为 {ws} 分，按目录顺序选中"
                if seat is not None:
                    lead = f"顶替离线的{seat.display_name}；" + lead
                self._decide(win, "chosen", lead, emit, at)
                for c in rest:
                    await self.sleep(0.25)
                    self._decide(c, "rejected", f"试答 {(c.trial or {}).get('score', 0)} 分，不如{win.display_name}的 {ws} 分",
                                 emit, at)
            await self.sleep(0.4)
        branch.state = "done" if branch.chosen() else "empty"
        emit("station.done", **at, state=branch.state, chosen=[c.agent_id for c in branch.chosen()])
        return branch.chosen()

    def _seats(self, live: list[Candidate]) -> list[list[Candidate]]:
        """Group candidates that compete for one seat (union-find over catalog.compete)."""
        profs = [self.registry.profile(c.agent_id) for c in live]
        parent = list(range(len(live)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(live)):
            for j in range(i + 1, len(live)):
                if compete(profs[i], profs[j]):
                    parent[find(i)] = find(j)
        groups: dict[int, list[Candidate]] = {}
        for i, c in enumerate(live):
            groups.setdefault(find(i), []).append(c)
        return sorted(groups.values(), key=lambda g: order_key(g[0].agent_id))

    def _decide(self, c: Candidate, decision: str, reason: str, emit: Emit, at: dict[str, Any]) -> None:
        c.decision, c.reason = decision, reason
        emit("decision", **at, agent_id=c.agent_id, decision=decision, reason=reason)

    async def _trial(self, c: Candidate, trial: Trial, emit: Emit, at: dict[str, Any], goal: str) -> None:
        emit("trial.start", **at, agent_id=c.agent_id, question=trial.question)
        if self.gateway is None:
            c.trial = {"score": 0, "note": "没有配置 Gateway"}
            emit("trial.done", **at, agent_id=c.agent_id, trial=c.trial, instance="", machine="")
            return
        holder: dict[str, str] = {}

        def started(instance: str, machine: str) -> None:
            holder["instance"] = instance
            self.registry.set_activity(instance, True, "trial", f"试答：{trial.question[:30]}")

        ans = await self.gateway.ask(c.agent_id, trial.question, metadata={"task_id": "trial", "upstream": goal[:80]},
                                     timeout=60.0, on_start=started)
        if holder.get("instance"):
            self.registry.set_activity(holder["instance"], False)
        s, note = score(trial, ans)
        c.trial = {"score": s, "note": note}
        emit("trial.done", **at, agent_id=c.agent_id, trial=c.trial, instance=ans.instance, machine=ans.machine)



# Recruiter trace line written when a trial begins: "试答 <agent_id>：<question>".
TRIAL_TRACE = re.compile(r"^试答 (?P<agent>[a-z0-9][a-z0-9-]*)：(?P<question>.*)$", re.S)


class RecruiterExplorer:
    """Client of the Loop Forest recruiter; it exposes the same run model under /api/explore."""

    name = "loop-forest"

    def __init__(self, base: str, transport: httpx.AsyncBaseTransport | None = None, poll: float = 0.4,
                 trials_path=None) -> None:
        self.base = base.rstrip("/")
        self.http = httpx.AsyncClient(trust_env=False, transport=transport, timeout=5.0)
        self.poll = poll
        self.trials_path = trials_path

    async def available(self) -> bool:
        try:
            await self.http.get(self.base + "/api/health", timeout=0.5)
            return True
        except httpx.HTTPError:
            return False

    async def supports_steps(self) -> bool:
        """Only a recruiter that says so gets step runs: an older one would explore the six stations instead."""
        try:
            r = await self.http.get(self.base + "/api/health", timeout=0.5)
            return r.status_code == 200 and r.json().get("steps") is True
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    async def explore_steps(self, run: Run, sel: Selection, timeout: float = 600.0) -> None:
        """Hand the steps to the recruiter; its branches call back POST /api/selections/{id}/steps/{key}/rank,
        where the service evaluates the rules and emits the events. Nothing is mirrored from its snapshot."""
        body = {"goal": run.goal, "selection_id": sel.selection_id, "steps": [s.public() for s in sel.steps]}
        r = await self.http.post(self.base + "/api/explore", json=body)
        r.raise_for_status()
        rid = r.json()["run_id"]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snap = (await self.http.get(f"{self.base}/api/explore/{rid}")).json()
            if snap.get("state") == "failed":
                raise RuntimeError(str(snap.get("error") or "recruiter run failed"))
            if snap.get("state") == "done" or all(st.final for st in sel.states.values()):
                return
            await asyncio.sleep(self.poll)
        raise TimeoutError("recruiter run did not finish")

    async def _remote_run(self, run: Run, emit: Emit, timeout: float = 600.0, **extra: Any) -> None:
        body: dict[str, Any] = {"goal": run.goal, "stations": [b.station for b in run.branches], **extra}
        r = await self.http.post(self.base + "/api/explore", json=body)
        r.raise_for_status()
        rid = r.json()["run_id"]
        questions = {t.station: t.question for t in load_trials(self.trials_path).values()} if self.trials_path else {}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snap = (await self.http.get(f"{self.base}/api/explore/{rid}")).json()
            self.mirror(run, snap, emit, questions)
            if snap.get("state") in ("done", "failed"):
                if snap.get("state") == "failed":
                    raise RuntimeError(str(snap.get("error") or "recruiter run failed"))
                return
            await asyncio.sleep(self.poll)
        raise TimeoutError("recruiter run did not finish")

    async def explore(self, run: Run, emit: Emit) -> None:
        await self._remote_run(run, emit)

    async def explore_seat(self, branch: Branch, emit: Emit, seat: Profile, exclude: set[str]) -> list[Candidate]:
        # seat/exclude are explicit so the recruiter does not have to parse the goal text
        tmp = Run(run_id="seat", goal=f"替补{seat.display_name}", branches=[branch])
        await self._remote_run(tmp, emit, timeout=300.0, seat=seat.agent_id, exclude=sorted(exclude))
        return [c for c in branch.chosen() if c.agent_id not in exclude and c.agent_id != seat.agent_id]

    @staticmethod
    def mirror(run: Run, snap: dict[str, Any], emit: Emit, questions: dict[str, str] | None = None) -> None:
        """Copy a recruiter snapshot into `run`, emitting one event per observed change.

        The recruiter has no per-candidate "trialing" field; a trial's start is read from its
        trace ("试答 <agent_id>：<question>"), and a result that shows up without one still gets
        its trial.start first, so every trial.done is preceded by a trial.start.
        """
        questions = questions or {}
        by_station = {b.station: b for b in run.branches}
        started: dict[str, dict[str, str]] = {}  # recruiter branch_id -> agent_id -> question
        for line in snap.get("trace") or []:
            if isinstance(line, dict) and line.get("kind") == "trial":
                m = TRIAL_TRACE.match(str(line.get("text") or ""))
                if m:
                    started.setdefault(str(line.get("branch_id") or ""), {})[m["agent"]] = m["question"]
        for s in snap.get("stations") or []:
            station = str(s.get("station") or "")
            b = by_station.get(station)
            if b is None:
                b = Branch(station=station, branch_id=str(s.get("branch_id") or f"b{len(run.branches) + 1}"))
                run.branches.append(b)
                by_station[station] = b
            at = {"station": b.station, "branch_id": b.branch_id}
            state = str(s.get("state") or "pending")
            if state != b.state and state in ("scanning", "trial") and b.state == "pending":
                emit("station.start", **at)
            known = {c.agent_id: c for c in b.candidates}
            for raw in s.get("candidates") or []:
                aid = str(raw.get("agent_id") or "")
                c = known.get(aid)
                if c is None:
                    c = Candidate(aid, str(raw.get("display_name") or aid), str(raw.get("avatar") or ""),
                                  int(raw.get("online") or 0), int(raw.get("total") or 0), float(raw.get("load") or 0))
                    b.candidates.append(c)
                    known[aid] = c
                    emit("candidate", **at, candidate=c.view())
                c.online, c.total, c.load = int(raw.get("online") or 0), int(raw.get("total") or 0), float(raw.get("load") or 0)
            traced = started.get(str(s.get("branch_id") or ""), {})
            for raw in s.get("candidates") or []:
                aid = str(raw.get("agent_id") or "")
                c = known[aid]
                if aid not in b.trial_started and (aid in traced or raw.get("trial")):
                    b.trial_started.add(aid)
                    question = questions.get(station) or traced.get(aid) or (raw.get("trial") or {}).get("question") or ""
                    emit("trial.start", **at, agent_id=aid, question=str(question))
                if raw.get("trial") and raw.get("trial") != c.trial:
                    c.trial = dict(raw["trial"])
                    emit("trial.done", **at, agent_id=aid, trial=c.trial, instance=str(c.trial.get("instance") or ""),
                         machine=str(c.trial.get("machine") or ""))
                decision = str(raw.get("decision") or "pending")
                if decision != c.decision:
                    c.decision, c.reason = decision, str(raw.get("reason") or "")
                    emit("decision", **at, agent_id=aid, decision=decision, reason=c.reason)
            if state != b.state:
                b.state = state
                if state in ("done", "empty"):
                    emit("station.done", **at, state=state, chosen=[c.agent_id for c in b.chosen()])
        if isinstance(snap.get("roster"), list):
            run.roster = snap["roster"]

    async def close(self) -> None:
        await self.http.aclose()


class ExploreService:
    def __init__(self, bus: EventBus, builtin: BuiltinExplorer, recruiter: RecruiterExplorer | None = None,
                 selections: SelectionService | None = None) -> None:
        self.bus = bus
        self.builtin = builtin
        self.recruiter = recruiter
        self.selections = selections
        self.runs: dict[str, Run] = {}
        self._tasks: set[asyncio.Task] = set()

    async def pick(self, steps: bool = False) -> Explorer:
        if self.recruiter is not None:
            if await (self.recruiter.supports_steps() if steps else self.recruiter.available()):
                return self.recruiter
        return self.builtin

    def parse_steps(self, steps: Any) -> list[Step]:
        """§9.6 steps, checked against the catalog (ValueError with a reason in Chinese)."""
        if self.selections is None:
            raise ValueError("服务没有加载能力目录，不能按步骤选人")
        return validate_steps(steps, self.selections.catalog)

    def emitter(self, kind: str, key: str, value: str, counter: Run | Any) -> Emit:
        def emit(event_type: str, **data: Any) -> None:
            counter.seq += 1
            self.bus.publish(kind, {key: value, "seq": counter.seq, "type": event_type, **data})
        return emit

    async def start(self, goal: str, stations: list[str] | None = None, steps: list[dict[str, Any]] | None = None,
                    initiator: Initiator | None = None, initiator_token: str | None = None) -> Run:
        """Start an exploration. With ``steps`` (§9.6) every step is chosen by the selection rules; without,
        the six-station flow runs as before. ``initiator_token`` is the initiator's login token (memory only);
        given without ``initiator`` it is verified here (InitiatorError when RDC does not accept it)."""
        if steps is None:
            explorer = await self.pick()
            run = Run(run_id="run-" + uuid.uuid4().hex[:10], goal=goal, branches=new_branches(stations),
                      explorer=explorer.name)
        else:
            parsed = self.parse_steps(steps)
            token = (initiator_token or "").strip() or None
            if token and initiator is None:
                initiator = await verify(token, self.selections.verifier if self.selections else None)
            explorer = await self.pick(steps=True)
            assert self.selections is not None  # parse_steps needs its catalog
            named = [{**s.public(), "capability_name": self.selections.catalog.name_of(s.capability)} for s in parsed]
            run = Run(run_id="run-" + uuid.uuid4().hex[:10], goal=goal, branches=step_branches(parsed),
                      explorer=explorer.name, steps=named, initiator=initiator)
            run._steps, run._token = parsed, token
        self.runs[run.run_id] = run
        self.spawn(self._drive(run, explorer))
        return run

    def spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _drive(self, run: Run, explorer: Explorer) -> None:
        emit = self.emitter("explore.event", "run_id", run.run_id, run)
        if run.steps is not None:
            await self._drive_steps(run, explorer, emit)
            return
        emit("run.start", goal=run.goal, stations=[b.station for b in run.branches], explorer=explorer.name)
        try:
            try:
                await explorer.explore(run, emit)
            except Exception:  # noqa: BLE001 - the recruiter is optional; finish the run in-process
                if explorer is self.builtin:
                    raise
                LOG.exception("recruiter failed on %s; continuing with the built-in explorer", run.run_id)
                run.branches, run.roster, run.explorer = new_branches([b.station for b in run.branches]), None, "built-in"
                emit("explorer.fallback", explorer="built-in")
                await self.builtin.explore(run, emit)
            if not run.roster:
                run.roster = run.build_roster()
            run.state = "done"
        except Exception as exc:  # noqa: BLE001 - a failed run must still release its waiters
            LOG.exception("explore %s failed", run.run_id)
            run.state, run.error = "failed", f"{type(exc).__name__}: {exc}"[:200]
            run.roster = run.build_roster()
        emit("run.done", state=run.state, roster=run.roster, error=run.error)
        run.done.set()

    async def _drive_steps(self, run: Run, explorer: Explorer, emit: Emit) -> None:
        assert self.selections is not None
        emit("run.start", goal=run.goal, stations=[b.station for b in run.branches], explorer=explorer.name,
             steps=[{k: s.get(k) for k in ("key", "title", "capability", "capability_name")} for s in run.steps or []],
             selection_id=run.run_id)
        token, run._token = run._token, None
        sel = self.selections.open(run.run_id, "explore", run.goal, run._steps, run.initiator, token, emit,
                                   {b.step: b.branch_id for b in run.branches})
        run.selection = sel
        try:
            if explorer is self.recruiter and self.recruiter is not None:
                try:
                    await self.recruiter.explore_steps(run, sel)
                except Exception:  # noqa: BLE001 - the recruiter is optional; the rules finish the run
                    LOG.exception("recruiter failed on %s; the built-in explorer finishes the steps", run.run_id)
                    run.explorer = "built-in"
                    emit("explorer.fallback", explorer="built-in")
            await self.builtin.explore_steps(run, sel, self.selections)
            run.state = "done"
        except Exception as exc:  # noqa: BLE001 - a failed run must still release its waiters
            LOG.exception("explore %s failed", run.run_id)
            run.state, run.error = "failed", f"{type(exc).__name__}: {exc}"[:200]
        finally:
            self.selections.close(sel, explorer=run.explorer)
        for b in run.branches:
            b.state = sel.states[b.step].state
        run.roster = sel.roster()
        emit("run.done", state=run.state, roster=run.roster, error=run.error)
        run.done.set()

    async def wait(self, run_id: str, timeout: float = 600.0) -> Run:
        run = self.runs[run_id]
        try:
            await asyncio.wait_for(asyncio.shield(run.done.wait()), timeout=timeout)
        except TimeoutError:
            pass
        return run
